"""Pause driver —— 给 chat.py + run_node.py 共用的 pause/resume 交互回路。

设计：
  - pause_event 透传给 user（**不经过 orchestrator 翻译**）—— 因为 child 主动 pause
    问的就是它要的精确技术细节（如 "NHC chain length = 3 还是 5?"），多一层翻译
    只会失真。chat.py 跟 run_node.py 都用这个。
  - 多级嵌套：找最深一层（叶子）paused ctx 先回答，cascade 自动 resume 父级
    run_node 调用（让父 loop 看到子 final_text 后继续）。
  - I/O 后端可换：默认走 stdin (`_default_ask`)，未来 web 部署只换 ask_fn。

调用者负责：
  - 已经把 pause 触发的 child run **注册到 pause registry**（agent_loop 内自动做）
  - 想要"测试模式 fake-orchestrator"也可以拦截 ask_fn，让 owner 写死答复。
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
from collections.abc import Awaitable, Callable
from typing import Any

from .agent_loop import end_pause, reinstate_pause, resume_loop, run_loop, write_pause_pending
from .llm import LLMMessage
from .conversation_store import UnconfirmedToolOutcome
from .pause import (
    PausedRunContext,
    PauseEvent,
    clear_pause,
    get_deepest_paused,
    get_paused_run,
    list_paused,
    register_pause,
)

log = logging.getLogger("pause_driver")


# Ask 函数签名：拿到 PauseEvent，返 user 的回答（async）。
#
# 回答有两种形态，**都要能原样穿过这条链**：
#   · str  —— 自由文本 / 裸序号（stdin、老前端）
#   · dict —— `{offer_id, choice_id, note}`，人点的那个按钮的**身份**
#
# 结构化那种是主路径：带上它，答复就是一次集合成员判定；压成文本就只能拿
# 文案去撞合法集，选项集一变就撞不上（2026-08-19 那次静默丢弃的引擎）。
AnswerValue = str | dict[str, Any]
AskFn = Callable[[PauseEvent], Awaitable[AnswerValue]]

# Finalize 函数签名：拿到 (state, harness, loop_result)，校验必需产物 + 写 summary
# 通常由 caller 传入 `core.executor.finalize_run` 的 partial。
FinalizeFn = Callable[..., Awaitable[dict]]


class AutomaticAnswer(str):
    """运行时根据审批模式作出的选择，保留自动来源。

    和人打出来的是同一个字符串（下游照常比较、照常回填），但来历不同：能力授权卡
    被替人拒掉，是「没有人在所以没批」，要记成被挡住的前提（RFC D6）；人亲手点的
    拒绝是一个决定，不记。来历只在这一处能确知 —— 结算时只剩一个字符串。
    """


class Unanswered(AutomaticAnswer):
    """A missing human decision, never an offered choice."""


class ReviewedChoice(dict):
    """An independently selected option with no human directive."""


def uses_independent_review() -> bool:
    return AUTO_APPROVE_ENABLED and _APPROVAL_POLICY in {"autonomous", "unattended", "continuous_research"}


def unattended() -> bool:
    return AUTO_APPROVE_ENABLED and _APPROVAL_POLICY in {"unattended", "continuous_research"}


async def _review_or_defer(event: PauseEvent, manual_ask: AskFn) -> AnswerValue:
    """A reviewer can resolve routine workflow choices but cannot mint grants."""
    from core import approvals, automatic_review

    ctx = get_paused_run(event.asking_run_id)
    kind = (event.metadata or {}).get("type")
    reason = needs_a_person(event)
    candidate = None
    if kind in approvals.PERMISSION_TYPES:
        # The operation ledger already checked both category and session grants.
        reason = "操作超出当前授权范围"
    elif not reason and ctx is not None and ctx.pause_event is event:
        policy, offer = _APPROVAL_POLICY, event.offer_id
        verdict = await automatic_review.review(ctx)
        if (get_paused_run(ctx.run_id) is not ctx or ctx.pause_event is not event
                or event.offer_id != offer):
            from core.session_driver import AdditionalPauseRequired
            raise AdditionalPauseRequired
        reason = verdict.reason
        if policy != _APPROVAL_POLICY or not uses_independent_review():
            reason = "审核期间审批模式已变更"
        elif offer and verdict.choice_id in event.choice_ids():
            candidate = ReviewedChoice(offer_id=offer, choice_id=verdict.choice_id)
    # The driver explicitly requested a fresh question. The only exception
    # here is who answers it. Never manufacture an approval for this turn.
    handoff = kind == "capability_grant" and (event.metadata or {}).get("network_review_event_id")
    no_person = unattended() and not handoff
    if ctx is not None:
        outcome = "selected" if candidate else "deferred"
        if no_person and not candidate:
            outcome = "denied" if kind in approvals.PERMISSION_TYPES else "unanswered"
        ctx.state.append_transcript(
            "automatic_review", policy=_APPROVAL_POLICY, offer_id=event.offer_id,
            tool_call_id=event.pending_tool_call_id, kind=kind,
            reason=reason or "缺少决策依据",
            outcome=outcome,
            choice_id=candidate["choice_id"] if candidate else None,
        )
    if candidate:
        return candidate
    if not no_person:
        return _clean_answer(await manual_ask(event))
    if kind in approvals.PERMISSION_TYPES:
        return AutomaticAnswer("deny")
    if _APPROVAL_POLICY == "continuous_research":
        return Unanswered(
            "未获得人工答复或新授权。保留原始目标和限制，搁置依赖该决定的操作。"
            "避免重复提问，推进已授权的独立研究。当前方向不可行就重查文献并重新设计。"
        )
    return Unanswered(
        "无人值守，未获得人工答复或新授权。保留原始目标，跳过依赖该决定的工作，"
        "尝试已授权的替代方案。没有可行方案时交付已有结果并说明阻碍，不要重复询问。"
    )


def auto_approve_answer(pause_event: PauseEvent) -> str:
    """档位替人答（:class:`AutomaticAnswer`）。选法见 :func:`_auto_approve_text`。"""
    return AutomaticAnswer(_auto_approve_text(pause_event))


def _auto_approve_text(pause_event: PauseEvent) -> str:
    """仅供旧版预设使用。常规审批档通过 resolve_pause_answer 复核。"""
    # structured_question 一并读推荐项：request_human_input 现在强制要求它
    # （台账 #3）。此前只有 decision_package 走这条，裸提问落到"选第一个"——
    # 那是任意值，实测选中过 "A: 等平台修复合约门"，autonomous 自己选了停摆。
    # capability_grant 一并读推荐项（#1068 补充三第 1 条）。
    #
    # 这张卡**带着** `recommended_option_index=1`（拒绝），设计上就是"没答就是没批"。
    # 可它此前落到下面那段"没带推荐项"的文案里，回给模型的是：
    #   「这个提问没有带 recommended_option_index……带上它重新提问」
    # 而 `request_network_access` 的参数里根本没有这个字段，照做只会拿到同一张卡、
    # 同一段话。**回给模型的话与事实不符，还叫它重问** —— 一个每次都重问的模型
    # 因此在一次 `_auto_resume_pauses` 里烧掉几十次 LLM 调用。
    #
    # 这里不是改成自动批准（无人值守下批不下来是设计本意），是让那条设计假定的
    # 「按推荐项自动拒绝」真的发生。
    if (pause_event.metadata or {}).get("type") in {
        "decision_package", "structured_question", "capability_grant",
    }:
        recommended_index = pause_event.recommended_index()
        if not pause_event.options:
            recommended_index = 0
        return str(recommended_index + 1)

    if pause_event.options:
        # 没带推荐项的（历史）提问：**不猜**。
        #
        # 曾经的兜底是"选第一个" —— 那是任意值，实测选中过
        # "A: 等平台修复合约门"，autonomous 自己选择了停摆（台账 #3）。
        # 试过改成"跳过看起来像等待的选项"，但那是关键词名单，"先等等" 就漏了：
        # 名单式护栏必然漏新写法，而这里是**承重**判据，漏一次就是一次卡死。
        #
        # 结构判据：没有推荐项 = 提问方自己也没说清哪个能推进 → 把这个事实
        # 如实回给它，让它带推荐项重问。这既不猜、也不卡（run 照常继续），
        # 而且 request_human_input 现在强制要求推荐项，所以循环必然收敛。
        return (
            "这个提问没有带 recommended_option_index，无人值守模式无法替你在"
            "选项间做选择（选任意一个都可能是让研究停摆的那个）。\n"
            "请重新评估后二选一：① 想清楚哪个选项最优，带上 "
            "recommended_option_index 重新提问；② 如果确实没有能推进的选项，"
            "那不是提问而是阻塞 —— 改调 report_blocker 如实登记。"
        )
    return "请按你的最佳专业判断推进，不需要更多输入。"


def _normalize_decision_override(answer: AnswerValue, options: list[str]) -> AnswerValue:
    """Normalize the special ``skip`` override used by decision packages.

    结构化答复（`{offer_id, choice_id, note}`）原样透传 —— 它已经带着按钮身份，
    没有可"归一化"的东西，而 `.strip()` 会当场炸（dict 没有这个方法）。
    """
    if isinstance(answer, dict):
        return answer
    answer = (answer or "").strip()
    if answer.lower() != "skip":
        return answer
    for i, option in enumerate(options, 1):
        if "abort" in str(option).lower():
            return str(i)
    return "ABORT"


def _clean_answer(value: AnswerValue) -> AnswerValue:
    """字符串去空白；结构化答复原样返回。

    整条链上但凡有一处写 `(answer or "").strip()`，人点的那个按钮的身份就在
    那里被抹掉 —— 而抹掉之后没人报错，只是退化成拿文案去撞合法集。
    """
    if isinstance(value, dict):
        return value
    return (value or "").strip()


async def resolve_pause_answer(
    pause_event: PauseEvent,
    manual_ask: AskFn,
) -> AnswerValue:
    """Resolve a pause consistently for stdin, chat queues, and future UIs.

    Assisted delegates to the user. Autonomous and unattended independently
    review eligible decisions. Only legacy presets can use a recommendation
    as the answer without review.

    返回值可能是 str，也可能是 `{offer_id, choice_id, note}` —— 后者是人点
    按钮时的**主路径**，必须原样交给 `resolve_answer` 做集合成员判定。
    2026-08-22 实测：这里曾经无条件 `.strip()`，平台前端传来的结构化答复
    直接 `AttributeError: 'dict' object has no attribute 'strip'`，异常被上层
    `except Exception` 兜住 → 表现成"答复没被受理"，决策卡片反复回来。
    """
    # 登记"我在等这个 pause 的答复" —— 于是"没人管"变成注册表里查得到的事实，
    # 不是靠假设。这里是**所有前端共用的入口**（chat 的异步队列 / run_node 的
    # stdin 都走它），登记接在这一处才不会漏掉某个前端。
    # 见 core/pause.py 的 _DRIVEN 说明（E2E-5a 82 分钟死锁）。
    from core import pause as _pause
    _rid = getattr(pause_event, "asking_run_id", "") or ""
    if _rid:
        _pause.claim_driver(_rid)
    try:
        if uses_independent_review():
            return await _review_or_defer(pause_event, manual_ask)
        if not AUTO_APPROVE_ENABLED or must_ask_a_person(pause_event):
            return _clean_answer(await manual_ask(pause_event))

        automatic = auto_approve_answer(pause_event)
        if (pause_event.metadata or {}).get("type") not in {
            "decision_package",
        }:
            return automatic

        try:
            answer = await asyncio.wait_for(
                manual_ask(pause_event),
                timeout=AUTO_APPROVE_COUNTDOWN_SEC,
            )
        except (TimeoutError, EOFError, KeyboardInterrupt):
            return automatic

        answer = _normalize_decision_override(answer, pause_event.options or [])
        return answer or automatic

    finally:
        if _rid:
            _pause.release_driver(_rid)


#: 收拾一批孤儿 pause 的上界。超了就清注册表放行 —— 宁可丢掉这次 resume，
#: 也不能让"防死锁"的机制自己变成死锁。
ORPHAN_PAUSE_RESOLVE_MAX_S = 600.0


async def _immediate(value: str) -> str:
    return value


class _LeftForAPerson(Exception):
    """孤儿链条里撞上一问只能由人本人答 —— 不替人答，整链停在这里。"""

    def __init__(self, run_id: str) -> None:
        super().__init__(run_id)
        self.run_id = run_id


async def _answer_unless_a_person_must(pause_event) -> AnswerValue:
    async def _leave_for_user(event):
        raise _LeftForAPerson(event.asking_run_id)

    if uses_independent_review():
        return await resolve_pause_answer(pause_event, _leave_for_user)
    if must_ask_a_person(pause_event) or _APPROVAL_POLICY == "assisted":
        raise _LeftForAPerson(getattr(pause_event, "asking_run_id", "") or "")
    return auto_approve_answer(pause_event)


async def resolve_orphan_pauses(state, orphans: list) -> bool:
    """把**没人管**的 pause 用 auto-approve 答掉，让无人值守真的能无人值守。

    "有没有人管"是注册表里的事实（`core.pause` 的 _DRIVEN），不是假设：
    创建 pause 的那一轮可能已经结束，没有任何人在等答复 —— 这时
    auto-approve 永远不会被调用，continuous/autonomous 也不敢动，于是无限期
    停住。E2E-5a 实测死锁 82 分钟。

    ⚠️ 这份实现原本只存在于 `chat.py`（CLI 路径）。平台路径
    （platform_runtime）只调了 `claim_driver` 登记、从不查 `undriven_pauses`，
    于是**同一个死锁在 UI 上原样复现**：2026-08-09 全表普查 19 个非终态
    session 无活进程、最久 63.9 小时。提到 core 里做单一真相源，两条路径
    共用 —— 防死锁机制自己"存在但没接到路径"，是这个仓库最贵的一次。

    返回是否真的处理了孤儿。做不成**绝不能把调用方拖住** —— 那就退化回
    它要治的死锁。失败就如实留痕、清注册表、放行。

    例外是「只能由人本人答」的那一问（`needs_a_person`）：它没人管时该做的
    就是等人，不是被这里替人答掉 —— 原样留着、返回 False，调用方据此停下。
    """
    import asyncio

    from core import pause as _pause

    if not orphans:
        return False
    ids = [c.run_id for c in orphans]
    waiting = [c.run_id for c in orphans
               if not unattended() and (needs_a_person(getattr(c, "pause_event", None))
                                        or _APPROVAL_POLICY == "assisted")]
    if waiting:
        _t(state, "orphan_pause_left_for_a_person", paused_runs=waiting)
        return False
    _t(state, "orphan_pause_detected", paused_runs=ids, policy=_APPROVAL_POLICY)
    try:
        from core.executor import finalize_run

        await asyncio.wait_for(
            drive_pause_chain(ask_fn=_answer_unless_a_person_must, finalize_fn=finalize_run),
            timeout=ORPHAN_PAUSE_RESOLVE_MAX_S,
        )
        if (_APPROVAL_POLICY == "continuous_research"
                and any(_pause.get_paused_run(ctx.run_id) is ctx for ctx in orphans)):
            _t(state, "orphan_pause_unresolved", paused_runs=ids)
            return False
        _t(state, "orphan_pause_resolved", paused_runs=ids)
        return True
    except _LeftForAPerson as left:
        # 链条中途冒出一问只能由人答：停在那里，注册表照旧（它就是在等人）。
        _t(state, "orphan_pause_left_for_a_person", paused_runs=[left.run_id])
        return False
    except UnconfirmedToolOutcome as exc:
        _t(state, "orphan_pause_outcome_unconfirmed", paused_runs=ids,
           error=str(exc)[:300], do_not_resubmit=True)
        return False  # Original physical/dispatch owner remains unresolved.
    except Exception as e:
        if uses_independent_review():
            from core.research_deadline import ResearchTimeExpired
            from core.session_driver import AdditionalPauseRequired
            if isinstance(e, ResearchTimeExpired):
                raise
            if isinstance(e, AdditionalPauseRequired):
                return False
            _t(state, "orphan_pause_resolve_failed", paused_runs=ids, error=type(e).__name__)
            return False
        # 兜底：无论如何把注册表清干净，否则下一轮又被同一批孤儿卡住
        for rid in ids:
            _pause.clear_pause(rid)
        _t(state, "orphan_pause_resolve_failed", paused_runs=ids,
           error=f"{type(e).__name__}: {e}")
        return True


def undriven_now() -> list:
    """当前"一个有人管的都没有"时返回全部 pause；否则返回空。

    判据放这里而不是各调用方各写一遍：只要还有**任何**一个 pause 有人在等，
    就说明控制权还在别人手上，抢方向盘会造出第二个控制平面
    （false-PROCEED 事故的第一环）。
    """
    from core.pause import list_paused, undriven_pauses

    paused = list_paused()
    if not paused:
        return []
    orphans = undriven_pauses()
    return orphans if len(orphans) == len(paused) else []


def _t(state, event: str, **fields) -> None:
    try:
        state.append_transcript(event, **fields)
    except Exception:
        pass

async def _default_ask(pause_event: PauseEvent) -> str:
    """默认 stdin 询问方式（chat.py + run_node.py 默认 backend）。

    特化：pause_event.metadata.type == 'decision_package' 时，调
    `_ask_decision_package` 走 ASCII 报告 + auto-approve countdown 路径。

    AUTO_APPROVE_ENABLED 时通用 request_human_input 路径也自动选：
      - 有 options → 选 options[0]
      - 无 options → 返回 "请按你的最佳专业判断推进，不需要更多输入。"
    """
    from core.approvals import PERMISSION_TYPES

    pause_type = (pause_event.metadata or {}).get("type")
    if pause_type == "decision_package":
        return await _ask_decision_package(pause_event)

    # 通用 request_human_input 路径
    print()
    print("=" * 60)
    asking = pause_event.asking_node_type or "?"
    print(f"[需要人工输入]（来自节点：{asking}）")
    print(f"问题：{pause_event.question}")
    if pause_event.context:
        print(f"\n背景：\n{pause_event.context}")
    if pause_event.options:
        print("\n选项：")
        for i, opt in enumerate(pause_event.options, 1):
            print(f"  [{i}] {opt}")
        if pause_type in PERMISSION_TYPES:
            print("  （请输入显示的选项或序号。讨论文字会保留待审批状态。）")
        else:
            print("  （或自由输入任意文本）")
    print("=" * 60)

    if needs_a_person(pause_event):
        print(f"⏸ 这一问要你本人答：{needs_a_person(pause_event)}")
    elif AUTO_APPROVE_ENABLED and not uses_independent_review() and not _is_high_risk(pause_event):
        picked = auto_approve_answer(pause_event)
        print(f"⚡ AUTO-APPROVE ON. 自动回复：{picked}")

    async def ask_stdin(_: PauseEvent) -> str:
        try:
            return await asyncio.to_thread(input, "Your answer: ")
        except (EOFError, KeyboardInterrupt):
            return ""

    return await resolve_pause_answer(pause_event, ask_stdin)


# ── decision_package 特化路径（auto-approve countdown）──────────────────────

# 每个 worker 只运行一个会话。建连和切档时由 session_driver.apply_autonomy 更新。
AUTO_APPROVE_ENABLED: bool = os.getenv("HARNESS_AUTO_APPROVE", "").strip() in {"1", "true", "yes"}
AUTO_APPROVE_COUNTDOWN_SEC: int = 5
_APPROVAL_POLICY = "legacy"

# **永不自动放行**的暂停类型。autonomous 的语义是"system-led, pauses only at
# high-risk points"（v21-collaboration-model.md），不是"什么都不问"。
# experiment 的批量写入 HITL、外部作业提交门都走这两个 type —— 把它们一起
# 自动放行等于把安全门拆了。
NEVER_AUTO_APPROVE_TYPES = frozenset({"highrisk_confirm", "permission"})


def _is_high_risk(pause_event) -> bool:
    """高危操作由操作账本核对授权。只有旧版全授权预设可绕过此检查。"""
    from shared.lib import dangerous_commands as _dc

    if getattr(_dc, "BYPASS_ENABLED", False):
        return False
    return (pause_event.metadata or {}).get("type") in NEVER_AUTO_APPROVE_TYPES


#: pause metadata 里的这个键 = 「这一问只能由人本人答」，值是给人看的理由。
#: 建卡的那一方按盘上事实写它（见下），自动作答的各条路只读它，不再各判一次。
NEEDS_A_PERSON_KEY = "needs_a_person"


class NonInteractiveHumanInputRequired(RuntimeError):
    """Raised in non-interactive runs when a pause genuinely requires a human (#1383)."""

    def __init__(self, pause_event: Any, reason: str = "") -> None:
        self.pause_event = pause_event
        self.reason = reason or getattr(pause_event, "question", "") or "human input required"
        super().__init__(self.reason)


def needs_a_person(pause_event) -> str | None:
    """这一问是不是**连续档也不能替人答**的那一类；是则返回理由。

    `_is_high_risk` 管的是「危不危险」—— 连续档里用户逐类授权过，所以放行。
    这里管的是「这件事归谁定」，跟授权了多少类别无关。现在有两种：

      · 项目里还没有研究，调度器在问研究什么（`request_human_input` 写）——
        研究什么只有用户能定。代答一次就是替用户开了题（2026-10-30 node20：
        一句「你好」被开成了三小时的硬碳储钠课题）。
      · 同一份产物已经被连续 REVISE 到上限，reviewer 还推荐再改一轮
        （`present_decision_package` 写）—— 再自动改下去不收敛，要人看一眼。

    理由由建卡方在**建卡那一刻**按盘上事实写定，随这一次呈递走；它不改变人能
    选什么，只改变「没人答时能不能替人答」。
    """
    reason = (getattr(pause_event, "metadata", None) or {}).get(NEEDS_A_PERSON_KEY)
    return str(reason) if reason else None


def must_ask_a_person(pause_event) -> bool:
    """自动作答的唯一闸：高危（非连续档）、能力授权（非连续档）、或这一问只能由人本人答。"""
    return (bool(needs_a_person(pause_event)) or _is_high_risk(pause_event)
            or _a_grant_waits_for_its_person(pause_event))


def _a_grant_waits_for_its_person(pause_event) -> bool:
    """能力授权需要本人批准。无人值守时按未授权处理，旧版 bypass 保留原有规则。"""
    if (getattr(pause_event, "metadata", None) or {}).get("type") != "capability_grant":
        return False
    from shared.lib import dangerous_commands as _dc

    return not getattr(_dc, "BYPASS_ENABLED", False)


def set_auto_approve(enabled: bool, countdown_sec: int = 5, *, policy: str = "legacy") -> None:
    """设置"要不要自动放行"这个进程级开关。

    **唯一合法的调用方是 `session_driver.apply_autonomy`** —— 它按会话声明的
    档位推导这个值。别的地方直接调，就等于绕开档位另开一个真相源（那正是
    `/auto_approve` 这条命令被删掉的原因）。
    """
    global AUTO_APPROVE_ENABLED, AUTO_APPROVE_COUNTDOWN_SEC, _APPROVAL_POLICY
    _APPROVAL_POLICY = policy
    AUTO_APPROVE_ENABLED = bool(enabled)
    AUTO_APPROVE_COUNTDOWN_SEC = max(1, int(countdown_sec))


async def _ask_decision_package(pause_event: PauseEvent) -> str:
    """渲染 decision package（已经在 pause_event.context 里） + 处理选项 / auto-approve。

    返答案字符串，格式：`<option_number>` (1-4) 或自由文本（user override / 加备注）。
    """
    print()
    # decision package 文本已经在 context 里（present_decision_package 工具构造好）
    print(pause_event.context)

    meta = pause_event.metadata or {}
    options = pause_event.options or []
    recommended_index = pause_event.recommended_index()
    recommended_number = recommended_index + 1
    recommended_label = (
        options[recommended_index]
        if 0 <= recommended_index < len(options)
        else "(unknown)"
    )

    if needs_a_person(pause_event):
        print()
        print(f"⏸ 这张卡要你本人选：{needs_a_person(pause_event)}")
    elif AUTO_APPROVE_ENABLED and not uses_independent_review():
        # 倒计时 + 自动选 recommended（user 按 enter 立刻执行，按数字 override）
        print()
        print(f"⚡ AUTO-APPROVE ON. Auto-selecting [{recommended_number}] {recommended_label} in "
              f"{AUTO_APPROVE_COUNTDOWN_SEC}s (input 1-{len(options)} to override, "
              "enter 'skip' to abort):")

    async def ask_stdin(_: PauseEvent) -> str:
        prompt = ("  > " if AUTO_APPROVE_ENABLED and not needs_a_person(pause_event)
                  else "Your choice: ")
        try:
            return await asyncio.to_thread(input, prompt)
        except (EOFError, KeyboardInterrupt):
            return ""

    answer = await resolve_pause_answer(pause_event, ask_stdin)
    if (AUTO_APPROVE_ENABLED and not uses_independent_review() and not needs_a_person(pause_event)
            and answer == str(recommended_number)):
        print(f"  → auto-executing [{recommended_number}]")
    return answer



#: 同一次呈递允许重问几次。超过就保持 pause —— 再问下去也是同一个答案，
#: 而无限追问会把一个非交互前端（auto-approve / 平台无人值守）钉死在循环里。
_DECISION_REASK_MAX = 3


async def execute_authorized_action(state, entry: dict | None) -> dict | None:
    """Dispatch the recorded target with the existing inputs and review feedback.

    Return the actual tool result, including a child pause or failure. The
    compatibility wrapper below retains the pause driver's boolean contract.
    """
    if not entry or entry.get("decision_state") != "action_authorized":
        return None
    target = str(entry.get("authorized_target_node") or "").strip()
    if not target:
        return None
    from shared.tools.run_node import _run_node_tool, legacy_decision_action

    feedback = entry.get("recommended_feedback") or ""
    # 人的直接指示必须跟着这次重跑走。选项标签写的是 "re-run source_node with
    # **reviewer** feedback"，实现也确实只转发 reviewer 那一份 —— 于是协作档下
    # 「打回去并说明为什么」的后半句结构上到不了节点：人说的话停在调度器的
    # 会话里，节点照着 reviewer 的意见重做一遍，调度器再把这一轮总结成
    # "你的意见已被采纳"。产物里没有，报告里有。
    #
    # 两份分开标注、不混成一句：人的指示优先级高于 reviewer 建议，
    # 节点必须能分辨谁说的。
    human_note = str(entry.get("human_note") or "").strip()
    orchestrator_reasoning = str(entry.get("orchestrator_reasoning") or "").strip()
    if human_note:
        feedback = (
            "【课题负责人的直接指示 —— 优先级高于下面的 reviewer 意见，必须逐条落到产物里】\n"
            f"{human_note}\n\n"
            "【reviewer 意见】\n"
            f"{feedback}"
        )
    elif orchestrator_reasoning:
        parts = [
            "【编排方返修依据（协调者自主判断，非用户直接指令，不得冒充人类授权或扩大任务权限）】\n"
            f"{orchestrator_reasoning}"
        ]
        if feedback:
            parts.append(f"【reviewer 意见】\n{feedback}")
        feedback = "\n\n".join(parts)

    def _note_dispatch_failure(reason: str) -> dict:
        # 名字刻意不叫 `_failed`：拒绝点扫盘（scripts/scan_refusal_sites.py）按
        # `_fail*` 前缀认「给模型的拒绝信封工厂」。这个函数不拒绝任何人，它是
        # **记一笔失败**并回答"起没起来"，登记成拒绝点会往棘轮里塞两条假账。
        state.append_transcript(
            "authorized_action_dispatch_failed",
            producing_run_id=entry.get("producing_run_id"),
            authorized_action=entry.get("authorized_action"),
            target_node=target,
            error=reason,
        )
        entry["action_last_failure"] = reason[:400]
        return {"status": "error", "error": reason}

    # 重跑带着**原任务**走，不是只带反馈（#1082 第 2 条，选的是 experiment owner
    # 倾向的 (b)）。此前这里只传 mode / reviewer_feedback / human_directive 三个
    # 框架键，而 experiment / observation / writing 声明的 expected_inputs 与这三
    # 个键**零交集** —— run_node 的输入契约检查据此拒绝，于是人选的 REVISE 对这
    # 三个节点从来没有真的执行过。补上原 node_inputs 之后交集自然成立，节点也拿
    # 得到 experiment_spec / prereg_artifact_id 这类任务锚点。
    #
    # 拿不到原输入时（升级前写下的旧 flow entry）不伪造一个：照旧只发三个框架
    # 键，该被拒就被拒 —— 但现在拒绝说得出口，见下面对返回值的判断。
    original_inputs = entry.get("producing_node_inputs")
    dispatch_inputs = {
        **(dict(original_inputs) if isinstance(original_inputs, dict) else {}),
        "mode": "revise",
        "reviewer_feedback": str(feedback)[:4000],
        "human_directive": human_note[:2000],
        **({"orchestrator_reasoning": orchestrator_reasoning[:2000]} if orchestrator_reasoning else {}),
    }
    inherited = {}
    from core.naming import same_node

    if same_node(target, entry.get("producing_node")):
        contract = entry.get("producing_dispatch_contract") or {}
        if same_node(contract.get("node_type"), target):
            inherited = {key: contract[key] for key in
                         ("task_instance_uuid", "task_contract_digest", "deliverable")
                         if contract.get(key) is not None}
    try:
        with legacy_decision_action(entry):
            result = await _run_node_tool(
                state, target, node_inputs=dispatch_inputs, **inherited)

    except UnconfirmedToolOutcome:
        raise  # Keep the original owner; do not ask for another decision.
    except Exception as exc:                      # noqa: BLE001
        return _note_dispatch_failure(f"{type(exc).__name__}: {exc}")
    # `_run_node_tool` 被**拒绝**时不抛异常，它 return 一个
    # `{"status": "error"}`（输入契约不满足、目标节点不可派发、绑定冲突……都走
    # 这条）。只 except 异常等于只认崩溃那一种失败形态：拒绝原样落到下面的
    # `return True`，于是「没起来」被记成「起来了」——pause 照常 resume、
    # `authorized_action_dispatch_failed` 不写、`action_last_failure` 为空，
    # 人选的 REVISE / REDIRECT 从此无声无息（#1082：experiment / observation /
    # writing 三个目标都能复现）。
    #
    # 判据落在**这个函数问的那个问题**上：目标节点这一轮到底跑没跑。失败的
    # 返回值和抛出的异常是同一个答案的两种写法，两种都要认。
    if isinstance(result, dict) and str(result.get("status") or "") == "error":
        return _note_dispatch_failure(str(result.get("error") or "run_node 返回 status=error，无错误正文"))
    return result


async def _execute_authorized_action(ctx, entry: dict | None) -> bool:
    result = await execute_authorized_action(ctx.state, entry)
    return not (isinstance(result, dict) and result.get("status") == "error")


def _cascade_tool_result(ctx, parent_ctx, result, child_summary: dict | None) -> dict:
    """级联恢复时回填给父 run 的那条 tool_result —— 与非暂停路径同一口径。

    有子 run 定稿后的 summary 就走 `_finish_child`（非暂停路径用的同一个函数），
    让 status/child_status/blockers、`subagent_call_end`、task 置 blocked、
    原决策的精确恢复全部按同一份规则发生；不新建自动审读/人工许可链。

    拿不到 summary（caller 没给 finalize_fn，或它自己抛了）才退回旧形状，并**说明
    这一份是降级的** —— 否则"按 loop 状态编出来的 success"和"子 run 真的成功了"
    在父 LLM 眼里一模一样，而那正是这条缺陷的形状。
    """
    fallback = {
        "status": "success" if result.status == "completed" else result.status,
        "child_run_id": ctx.run_id,
        "child_node_type": ctx.harness.node_type,
        "child_turns": result.turns,
        "final_text_preview": (result.final_text or "")[:500],
        "resumed_from_pause": True,
    }
    if child_summary is None:
        fallback["child_status"] = None
        fallback["child_summary_unavailable"] = (
            "拿不到子 run 定稿后的 summary，上面的 status 是按 loop 状态推的 —— "
            "它分不出 blocked / incomplete，别拿它当「任务做成了」")
        return fallback
    try:
        from shared.tools.run_node import _finish_child

        out = _finish_child(
            parent_ctx.state,
            ctx.harness.node_type,
            (ctx.state.hook_state or {}).get("node_inputs"),
            child_summary,
            ctx.harness,
            None,
            # 派它出来的那一次 run_node 调用（#1052）：`subagent_call_end` 与当初的
            # `subagent_call_start` 同一个身份。
            dispatch_id=ctx.state.parent_dispatch_id,
        )
    except UnconfirmedToolOutcome:
        raise
    except Exception as exc:                      # noqa: BLE001
        log.warning("cascade _finish_child failed for child %s: %s", ctx.run_id, exc)
        fallback["child_status"] = child_summary.get("status")
        fallback["child_summary_unavailable"] = f"{type(exc).__name__}: {exc}"[:300]
        return fallback
    out["resumed_from_pause"] = True
    return out


def _resolve_offered_choice(
    pause_event: "PauseEvent", answer: dict,
) -> tuple[str, str] | None:
    """把 App Server 的结构化答复 `{offer_id, choice_id, note}` 解成权威文本。

    返回 `(交给 LLM 的答复文本, 权威动作描述)`；**解不出返回 None**，调用方
    据此保持 pause。

    为什么需要它：`AnswerValue = str | dict` 是这条链上正式的契约，App Server
    带 choice 作答时给的就是 dict。但此前只有 `decision_package` 一支
    （`_settle_decision_answer`）会把 dict 结算成文本，其它 pause 类型
    —— 包括调度器实际最常发的 `structured_question` —— 把 dict 原样交给
    `resume_loop(ctx, response_text: str)`，而它第一件事就是
    `response_text[:200]`：`unhashable type: 'slice'`。
    也就是说**点任何一个结构化选项都会把整个 run 崩掉**。

    解不出就拒绝而不是猜：choice_id 不在本次呈递的选项集里、或回答的是上一次
    呈递（offer_id 对不上），都意味着这次授权没有发生。按 2026-08-19 的规矩，
    拿一个没被受理的答复去 resume，就是"点了没反应、卡片又回来了"的形状。
    """
    choice_id = str(answer.get("choice_id") or "").strip()
    if not choice_id:
        return None
    offered_id = pause_event.offer_id
    given_id = str(answer.get("offer_id") or "").strip()
    if offered_id and given_id and given_id != offered_id:
        return None
    chosen = next(
        (d for d in pause_event.option_details() if str(d.get("id") or "") == choice_id),
        None,
    )
    if chosen is None:
        return None
    label = str(chosen.get("label") or choice_id)
    description = str(chosen.get("description") or "").strip()
    note = str(answer.get("note") or "").strip()
    parts = [label]
    if description:
        parts.append(description)
    if note:
        parts.append(note)
    return "\n\n".join(parts), label


def _answer_text(answer: AnswerValue) -> str:
    """resume 回填给 LLM 的必须是文本。结构化答复在这里收敛 —— 权威动作由
    describe_recorded_decision 单独带过去，LLM 不需要再解读一遍。"""
    if isinstance(answer, AutomaticAnswer):
        return answer
    if isinstance(answer, dict):
        return " ".join(
            x for x in (str(answer.get("choice_id") or ""),
                        str(answer.get("note") or "")) if x).strip()
    return str(answer or "")


async def _settle_decision_answer(
    ctx, ask: "AskFn", answer: AnswerValue,
) -> tuple[str, str | None, bool]:
    """把 decision package 的答复记进账本；认不出就**带着合法出口重问**。

    返回 `(最终答复, 权威动作描述, 是否被受理)`。

    为什么重问而不是"记一笔就继续"：认不出选择意味着这次授权根本没发生。
    继续 resume 等于让 run 在"人没做决定"的前提下往下走 —— 而下游那道门禁
    仍然拦着，于是它只能回到同一个收尾点重新呈递。人看到的就是"点了没反应，
    卡片又回来了"。**答复没被受理 ≠ 人没回答，它是契约违规，必须当场说出来。**
    """
    from shared.tools.library.decision_package import (
        describe_recorded_decision,
        record_decision_answer,
    )

    # CLI replies also remain a conversation until a decision is actually made.
    from core.pause_dialogue import discuss_pause, exact_pause_answer

    while isinstance(answer, str) and exact_pause_answer(ctx.pause_event, answer) is None:
        if isinstance(answer, Unanswered):
            return answer, None, False
        selection, _ = await discuss_pause(
            ctx.state, ctx.harness, ctx.llm, ctx.pause_event, answer,
        )
        if selection is not None:
            answer = selection
            break
        answer = await ask(ctx.pause_event)
        if not answer:
            return "", None, False

    payload = ctx.pause_event.to_dict()
    for attempt in range(_DECISION_REASK_MAX):
        if isinstance(answer, Unanswered):
            return answer, None, False
        try:
            if isinstance(answer, (ReviewedChoice, AutomaticAnswer)):
                entry = record_decision_answer(ctx.state, payload, answer, decided_by="auto")
            else:
                entry = record_decision_answer(ctx.state, payload, answer)
        except Exception as e:          # 记账炸了不该把 run 拖下水
            log.warning("record_decision_answer failed: %s", e)
            if isinstance(answer, ReviewedChoice):
                return "", None, False
            return answer, None, True
        rejection = (entry or {}).get("decision_rejection")
        if not rejection:
            # ── 答复被受理 = pause 结束 ────────────────────────────────────
            #
            # 下面那一步（运行时执行人授权的动作）可以跑几小时。在那之前就把
            # pause 的终点记下来：注册表清掉、pause_pending.json 删掉、transcript
            # 写 `loop_resume`。否则这几小时里每个投影都还说「在等人」，而人
            # （或连续档替人）早就答过了 —— 卡片挂一整个重跑，插话只能进收件箱
            # （2026-10-28 qinp 现场）。EDIT 例外：它的语义就是"停在这里等你改"。
            recorded = describe_recorded_decision(entry)
            if (entry or {}).get("decision_state") != "awaiting_manual_edit":
                end_pause(ctx, response_preview=_answer_text(answer),
                          recorded_decision=recorded, answer_accepted=True)
            # ── 人的决定由**运行时**执行（Move 1d 续）─────────────────────
            #
            # 此前这里只记账就 resume，把"去起哪个节点"还给调度器 —— 于是它又
            # 拿回了排序权，于是又需要一排墙防它起错：「上一个 flow 没走完」、
            # 「同一个 flow 重复授权」、「redirect 踢皮球」全是这个窗口的产物。
            #
            # 这一刻是框架**唯一确知人选了什么**的时刻，也是唯一知道该起谁的
            # 时刻（`authorized_target_node` 就在手上）。把执行也放在这里，那个
            # 窗口就不存在了 —— 不是拦住调度器起错，是它根本没有起的机会。
            if not await _execute_authorized_action(ctx, entry):
                # 运行时没能执行人的决定 —— **重新**停下来，把失败带回给人重新裁决。
                # 交回调度器等于把一个不一致的状态甩给它，然后再用一道墙拦它。
                # 上面已经把 pause 记成结束了，所以这里是一次新的 pause：注册表、
                # 磁盘标记、transcript 三处都要重新挂上，人看到的那张卡带着失败原因。
                retry_event = PauseEvent.from_payload({
                    **payload,
                    "question": "上一次授权的动作没能执行，请重新裁决。",
                    "context": (f"⚠️ 运行时尝试执行你选的 "
                                f"{(entry or {}).get('authorized_action')!r}"
                                f"（目标 {(entry or {}).get('authorized_target_node')!r}）"
                                f"但失败了：{(entry or {}).get('action_last_failure')}\n\n"
                                + str(payload.get("context") or "")),
                }, pending_tool_call_id=ctx.pause_event.pending_tool_call_id)
                reinstate_pause(ctx, retry_event, reason="authorized_action_dispatch_failed")
                answer = await ask(retry_event)
                if answer:
                    continue
                return answer, None, False
            if (entry or {}).get("decision_state") == "awaiting_manual_edit":
                # EDIT 的文案自己写着 **pauses for you to edit** —— 那它就不该
                # resume。此前它 resume 回调度器，只为了让 hook 告诉它"等着"，
                # 而那正是最后一个**调度器手握控制权却有 flow 开着**的窗口：
                # 「上一个 flow 没走完」那道墙唯一剩下的可达触发条件。
                #
                # 现在这一级保持 pause，人改完外部产物后对**同一次呈递**再作答
                # （选 PROCEED / REVISE）。调度器全程不参与，那道墙随之无处可撞。
                ctx.state.append_transcript(
                    "decision_manual_edit_holds_the_pause",
                    producing_run_id=(entry or {}).get("producing_run_id"))
                answer = await ask(PauseEvent.from_payload({
                    **payload,
                    "question": "编辑完成了吗？改完外部产物后，对同一次呈递重新作答。",
                    "context": ("你选择了 EDIT —— 本 run 停在这里等你。\n"
                                "改完 artifact / KB 之后，选 PROCEED（接受并继续）"
                                "或 REVISE（带反馈重跑）。\n\n"
                                + str(payload.get("context") or "")),
                }, pending_tool_call_id=ctx.pause_event.pending_tool_call_id))
                if answer:
                    continue
                return answer, None, False
            # resume 回填给 LLM 的必须是文本。结构化答复在这里收敛 —— 权威动作
            # 由 describe_recorded_decision 单独带过去，LLM 不需要再解读一遍。
            if isinstance(answer, ReviewedChoice):
                return AutomaticAnswer(_answer_text(answer)), recorded, True
            answer = _answer_text(answer)
            return answer, recorded, True

        legal = ", ".join(rejection.get("legal_choice_ids") or []) or "（本次呈递没有可选项）"
        note = (f"⚠️ 上一个答复没被受理：{rejection.get('error')}\n"
                f"本次呈递的合法选项：{legal}")
        log.warning("decision answer rejected (%s): %s", rejection.get("code"), legal)
        if attempt == _DECISION_REASK_MAX - 1:
            break
        # 重问的是**同一次呈递**（offer_id 不变），只在前面加上为什么被拒。
        reask = PauseEvent.from_payload(
            {**payload, "context": f"{note}\n\n{payload.get('context') or ''}"},
            pending_tool_call_id=ctx.pause_event.pending_tool_call_id,
        )
        answer = await ask(reask)
        if not answer:
            break
    return answer, None, False


# ── 转发的卡跟着叶子的答复走（#1254）────────────────────────────────────────
#
# 子节点停下来问人时，它的父 run（通常是调度器）跟着停、把同一张卡转给人看。叶子的答复一受理，
# 运行时就续跑叶子 —— 一跑可能几十分钟到几小时 —— 跑完才轮到父 run 记 `loop_resume`（#1083）。
# 这段时间里父 run 的投影一直说「等你回答」，而那个问题早就有了答复：人在卡片上再点、在聊天框
# 里再打，都落空（#1254：0.5.6 Windows，子节点又跑了一个小时，人连打六次「允许」）。
# 和 #1261 修决策卡的是同一个洞，那次只修了顶层、普通 pause 原样，转发这条路一直没补。
#
# 父 run 的注册表条目**留着**：叶子跑完时级联要靠 `get_paused_run(parent)` 找到它续跑。收起的只是
# 「等人」的三个投影：transcript 的 `loop_resume`、磁盘标记、`resume_recorded`。


def _settle_relays(leaf: PausedRunContext) -> None:
    """叶子的问题有了受理的答复 → 沿途转发这张卡的祖先不再「等人」。

    同一个父 run 下还有别的子 run 停着等人（并行派发）：父 run 改呈那一张，不收起。
    """
    child = leaf
    while child.parent_run_id:
        # A detached question is not a relay of the coordinator's own offer.
        # Permission settlement calls here directly, outside drive_pause_chain.
        if _background_owner(child) is not None:
            return
        parent = get_paused_run(child.parent_run_id)
        if parent is None:
            return
        waiting = [c for c in list_paused()
                   if c.parent_run_id == parent.run_id and c.run_id != child.run_id
                   and _background_owner(c) is None]
        if waiting:
            _present_again(parent, waiting[0].pause_event, reason="sibling_still_waiting")
            return
        if not parent.resume_recorded:
            parent.resume_recorded = True
            parent.state.append_transcript(
                "loop_resume",
                pending_tool_call_id=parent.pending_tool_call_id,
                response_preview=f"子 run {leaf.run_id} 的问题已有答复，正在继续"[:200],
                recorded_decision=None,
                cascaded_from_run_id=leaf.run_id,
                awaiting_child_run_id=child.run_id,
            )
            try:
                (parent.state.root / "pause_pending.json").unlink(missing_ok=True)
            except Exception:
                pass
        child = parent


def _present_again(parent: PausedRunContext, pause_event: PauseEvent, *, reason: str) -> None:
    """父 run 重新转发一张卡。**父 run 自己的 `pending_tool_call_id` 不变** —— 它是那次 `run_node`
    调用的 id，级联回填子 run 结果时要靠它找到那条 tool 消息；子 run 的 id 不能盖过去。"""
    relayed = dataclasses.replace(pause_event, pending_tool_call_id=parent.pending_tool_call_id)
    parent.pause_event = relayed
    parent.resume_recorded = False
    register_pause(parent)
    turn = getattr(parent.state, "turn", None)
    parent.state.append_transcript(
        "loop_pause", turn=turn, **relayed.to_dict(),
        reinstated=True, reason=reason, relayed_from_run_id=pause_event.asking_run_id or None,
    )
    write_pause_pending(parent.state, relayed, turn or 0)


def _relay_again(run_id: str) -> None:
    """叶子续跑之后又停下来问人：已经收起的祖先重新转发这一张新卡。"""
    child = get_paused_run(run_id)
    while child is not None and child.parent_run_id:
        parent = get_paused_run(child.parent_run_id)
        if parent is None or not parent.resume_recorded:
            return
        _present_again(parent, child.pause_event, reason="child_paused_again")
        child = parent


def _handoff_unconfirmed(ctx):
    """Return an answered child's work to its original owner, without finalizing it."""
    from core import research_isolation
    from core.pause import unregister_active
    from shared.tools.run_node import isolate_paused_background

    if get_paused_run(ctx.run_id) is not None:
        return False
    if isolate_paused_background(ctx):
        return True
    parent = get_paused_run(ctx.parent_run_id) if ctx.parent_run_id else None
    if parent is None or not research_isolation.active(parent.state):
        return False
    phase = (parent.pause_event.metadata or {}).get("runtime_phase_parent") or {}
    if not ctx.parent_tool_call_id and phase.get("child_run_id") != ctx.run_id:
        return False
    # The checkpoint owns the effect. A stale executor registration would
    # prevent the next turn from ever rejoining it.
    unregister_active(ctx.run_id, status="interrupted")
    return True


async def _resume_owned(ctx, work):
    try:
        return await work
    except UnconfirmedToolOutcome:
        if not _handoff_unconfirmed(ctx):
            raise
        return None


async def _resumed_child_receipt(ctx, parent, result, summary):
    from core import research_isolation
    from core.child_dispatch import finish_paused_tool
    from shared.tools.run_node import _unknown_child

    if result is not None:
        try:
            payload = _cascade_tool_result(ctx, parent, result, summary)
            return await finish_paused_tool(
                parent.state, ctx.parent_tool_call_id, ctx.run_id, payload, messages=parent.messages)
        except UnconfirmedToolOutcome:
            if not research_isolation.active(parent.state):
                raise
            # The enclosing tool has not confirmed its own outcome even if
            # its nested child is complete. Preserve the child's real receipt.
            return dict(status="interrupted", outcome="unknown", do_not_resubmit=True,
                        child_run_id=ctx.run_id, outer_tool_incomplete=True)
    return _unknown_child(parent.state, ctx.state.node_type, ctx.state.parent_dispatch_id,
                          run_id=ctx.run_id)


def _background_owner(ctx):
    """Only an exact detached dispatch may leave the automatic answer chain."""
    from core.session_driver import can_continue_with_background
    from shared.tools.run_node import _BG_PAUSED_CONTINUATIONS

    saved = _BG_PAUSED_CONTINUATIONS.get(ctx.run_id)
    if not saved:
        return None
    parent = saved["parent_state"]
    dispatch_id = saved.get("dispatch_id")
    dispatch = getattr(parent, "_child_dispatches", {}).get(dispatch_id) or {}
    if (can_continue_with_background(parent) and dispatch.get("background")
            and dispatch.get("child_run_id") == ctx.run_id
            and ctx.state.parent_dispatch_id == dispatch_id
            and parent.execution.contains(ctx.state.execution)):
        return parent


async def _continue_background(parent, ctx, work, finalize_fn):
    """Wait for the original answer to be consumed, not for hours of child work."""
    from core import cancellation
    from core.pause import unregister_active
    from shared.tools.run_node import finish_background_continuation, isolate_paused_background

    async def resume():
        try:
            result = await work
            if result.status == "paused":
                return  # same continuation, fresh offer
            summary = await finalize_fn(ctx.state, ctx.harness, result, ctx.llm,
                                        depth=ctx.state.depth, sub_run_id=ctx.state.sub_run_id)
            if not isinstance(summary, dict) or summary.get("do_not_resubmit"):
                raise UnconfirmedToolOutcome("Background work has no confirmed completion")
            finish_background_continuation(ctx.run_id, summary)
        except (Exception, cancellation.RunCancelled, asyncio.CancelledError) as exc:
            if get_paused_run(ctx.run_id) is ctx:
                raise  # acceptance failed, the original card is still live
            parent.append_transcript("research_background_resume_interrupted",
                                     child_run_id=ctx.run_id, error=type(exc).__name__)
            if not isolate_paused_background(ctx):
                unregister_active(ctx.run_id, status="interrupted")
            if not isinstance(exc, Exception) and parent.execution.signal:
                raise

    task = parent.execution.create_task(resume(), name=f"child-dispatch:{ctx.state.parent_dispatch_id}")
    while get_paused_run(ctx.run_id) is ctx and not task.done():
        await asyncio.wait({task}, timeout=0.05)
    if task.done():
        task.result()


async def drive_pause_chain(
    *,
    ask_fn: AskFn | None = None,
    finalize_fn: FinalizeFn | None = None,
) -> str:
    """处理所有 paused run，cascade resume 直到回到顶层 completed / 再次 paused。

    流程：
      1. 找到 pause registry 里**最深**那级 paused ctx（叶子）
      2. ask_fn 显示 question 给 user，读答复
      3. resume_loop(ctx, answer) → 继续那级 run
      4. 如果那级又 pause → 回到 1
      5. 如果那级 completed / cancelled / failed → 它的 parent 的 run_node 工具结果需要更新
         为 child 完成状态，然后 resume parent（已经在 pause 状态）
      6. 最终：顶层完成 → 返回 final_text

    finalize_fn：若提供，**leaf child resume 完成后**会调它校验必需产物 + 写
        summary.json（确保 paused→resumed→completed 的 run 跟 1-shot run 写一致）。
        签名：`async finalize_fn(state, harness, loop_result, llm, depth=, sub_run_id=)`
        通常 caller 传 `core.executor.finalize_run`。

    返回最终（最顶层）assistant 文本。如果什么 paused 都没有立即返 ""。
    """
    ask = ask_fn or _default_ask
    final_text: str = ""
    auto_answers: dict[str, tuple[tuple, int]] = {}

    while True:
        ctx = get_deepest_paused()
        if ctx is None:
            break

        # 1+2. 问 user
        answer = await ask(ctx.pause_event)
        if not answer:
            answer = "(user 取消 / 没回答)"

        from core import approvals, research_isolation
        # An inner resume starts a fresh model loop. Reworded questions or
        # changing recommendations must not monopolize a single outer turn.
        yield_unanswered = False
        permission = (ctx.pause_event.metadata or {}).get("type") in approvals.PERMISSION_TYPES
        if (isinstance(answer, (AutomaticAnswer, ReviewedChoice)) and unattended()
                and research_isolation.active(ctx.state)):
            from core.research_progress import KEY
            watch = research_isolation.root(ctx.state).hook_state.get(KEY) or {}
            recent = tuple(watch.get("recent") or ())
            previous, count = auto_answers.get(ctx.run_id, ((), 0))
            count = count + 1 if previous == recent else 1
            auto_answers[ctx.run_id] = (recent, count)
            if count >= _DECISION_REASK_MAX:
                yield_unanswered = True
                answer = (AutomaticAnswer("deny") if permission else
                          Unanswered("连续提问未取得新证据，未获得用户授权。改做独立研究。"))
                ctx.state.append_transcript("research_decisions_deferred", count=count,
                                            tool_call_id=ctx.pending_tool_call_id)
        if permission:
            try:
                approvals.choice_for(ctx.pause_event.to_dict(), answer)
            except approvals.ApprovalError as exc:
                ctx.state.append_transcript("pause_answer_not_offered", error=str(exc),
                                            offer_id=ctx.pause_event.offer_id)
                final_text = str(exc)
                return final_text  # retain the request; never spin on a malformed answer source

        # 2.5（#155）：decision package 的答复，在这里**机械记账**人工的真实选择。
        # 这是框架唯一确知"用户选了哪个"的时机 —— present_decision_package 只
        # unwind 出 pause，答复本身是回给 orchestrator LLM 的文本。没有这步，
        # "人工是否授权本次 reviewer retry / 是否 PROCEED"就只能靠 LLM 自述。
        _meta = (ctx.pause_event.metadata or {})
        # #183：记账拿到的**权威动作**要一路带到 resume 回填里 —— 只把人工原始
        # 文本（常是裸数字 "1"）交回 LLM，它会按最常见的选项集重新解读，与账本
        # 分叉（实测：review-failed 集里 [1]=RETRY REVIEWER 被复述成 PROCEED）。
        _authoritative: str | None = None
        # 结构化答复（dict）在 decision_package 之外没有任何一层结算它 ——
        # 直接进 resume_loop 就是 `dict[:200]`。见 _resolve_offered_choice。
        if isinstance(answer, dict) and _meta.get("type") not in {
            "decision_package", "highrisk_confirm", "permission", "capability_grant",
        }:
            _resolved = _resolve_offered_choice(ctx.pause_event, answer)
            if _resolved is None:
                ctx.state.append_transcript(
                    "pause_answer_not_offered",
                    offer_id=ctx.pause_event.offer_id,
                    answered_offer_id=str(answer.get("offer_id") or ""),
                    choice_id=str(answer.get("choice_id") or ""),
                    offered=list(ctx.pause_event.choice_ids()),
                )
                return final_text
            if isinstance(answer, ReviewedChoice):
                answer = AutomaticAnswer(_resolved[0])
            else:
                answer, _authoritative = _resolved
        if _meta.get("type") == "decision_package" and not isinstance(answer, Unanswered):
            answer, _authoritative, _accepted = await _settle_decision_answer(ctx, ask, answer)
            if not _accepted:
                # 答复没被受理（不在本次呈递的选项集里 / 回答的是上一次呈递）。
                #
                # 这一级**保持 pause**，绝不拿一个没被受理的答复去 resume ——
                # 那正是 2026-08-19 死循环的形状：答复被静默丢弃，run 照样往下走，
                # 走到同一个收尾点再呈递一次，人再点一次再丢一次。
                # 决定没做出来，就该如实停在"等人"上。
                if not unattended():
                    return final_text
                answer = Unanswered(
                    "自动审核未能完成这项决策。不得视为用户批准，请交代障碍和已有结果。"
                )
        # pause 类型 writing_gate_override 已随 writing-gate 整套退场（判决拆除第三波）。

        # 答复已受理：沿途转发这张卡的祖先先收起「等人」（#1254），再去续跑叶子。
        background = _background_owner(ctx) if finalize_fn and unattended() else None
        if background is None and not permission:
            _settle_relays(ctx)

        # 3. resume 这级
        work = resume_loop(ctx, answer, recorded_decision=_authoritative,
                           **({"yield_unanswered": True} if yield_unanswered else {}))
        if background is not None:
            await _continue_background(background, ctx, work, finalize_fn)
            continue
        result = await _resume_owned(ctx, work)

        if result is not None and result.status == "paused":
            # 同一级又 pause 了（agent 在 resume 之后又调了 request_human_input）
            # ctx 已被 clear，run_loop 内重新注册了新 ctx → 下次循环捡起来。
            # run_node binds this edge after the child's first pause. A new
            # question replaces its context, not the suspended parent call.
            # Without the exact edge the completed child cannot cascade, and
            # the retained parent relay is mistaken for a fresh human question.
            renewed = get_paused_run(ctx.run_id)
            if (renewed is not None and renewed.run_id == ctx.run_id
                    and renewed.parent_run_id == ctx.parent_run_id
                    and not renewed.parent_tool_call_id):
                renewed.parent_tool_call_id = ctx.parent_tool_call_id
            # 祖先刚才已经收起了转发的卡，这张新卡要重新转发上去，人才看得见。
            _relay_again(ctx.run_id)
            continue

        # Complete the entire suspended chain before selecting another human
        # question. A retained ancestor relay belongs to the leaf operation's
        # owner; presenting it as a new leaf would apply that approval to the
        # wrong run after a three-or-more-level child finishes.
        finalize_current = True
        while True:
            # 4a. leaf 完成 / cancel / 失败：写 summary（如果 caller 提供了 finalize_fn）
            #
            # **接住返回值**（#1083 第 2 条）。此前这里把它丢掉，于是级联回填给父 run
            # 的是 `LoopResult.status` —— 那个词表只有 completed/failed/cancelled/
            # void/paused 五种，`blocked` 和 `incomplete` 的子 run 到父 run 眼里
            # 一律变成 `success`。定稿后的终态只在这份 summary 里。
            child_summary: dict | None = None
            if result is not None and finalize_fn is not None and finalize_current:
                try:
                    child_summary = await finalize_fn(
                        ctx.state, ctx.harness, result, ctx.llm,
                        depth=ctx.state.depth, sub_run_id=ctx.state.sub_run_id,
                    )
                except UnconfirmedToolOutcome:
                    if not _handoff_unconfirmed(ctx):
                        raise
                    result = None
                except Exception as e:
                    log.warning("finalize_fn failed for run %s: %s", ctx.run_id, e)
            if not isinstance(child_summary, dict):
                child_summary = None

            # 4b. cascade 给 parent（如果有）
            if ctx.parent_run_id and ctx.parent_tool_call_id:
                parent_ctx = get_paused_run(ctx.parent_run_id)
                if parent_ctx is not None:
                    # 子 run 的收尾**与非暂停路径同一口径**（#1083 第 2 条）。
                    #
                    # 非暂停路径走 `run_node` → `_finish_child`：写
                    # `subagent_call_end(child_status=…)`、子 run 非 completed 时把绑定的
                    # task 置为 blocked、按 summary 返回 status/child_status/blockers/
                    # missing_required_outputs；完成不再登记新的 post-producing flow。
                    # 级联路径以前一样都不做 —— 于是「暂停过一次」这件事本身改变了
                    # 收尾语义：父 LLM 看到 success、blockers 丢失、审查义务不登记。
                    # 同一个问题两条路答不一样，就一定会分叉。
                    from core import research_isolation
                    from core.conversation_store import tool_result_is_unconfirmed

                    new_payload = await _resumed_child_receipt(ctx, parent_ctx, result, child_summary)
                    pending = tool_result_is_unconfirmed(new_payload)
                    if pending and research_isolation.active(parent_ctx.state):
                        original = next(call for msg in reversed(parent_ctx.messages)
                                        for call in msg.tool_calls or ()
                                        if call.get("id") == ctx.parent_tool_call_id)
                        research_isolation.remember(parent_ctx.state, original)
                    for i in range(len(parent_ctx.messages) - 1, -1, -1):
                        m = parent_ctx.messages[i]
                        if (m.role == "tool"
                                and m.tool_call_id == ctx.parent_tool_call_id):
                            parent_ctx.messages[i] = LLMMessage(
                                role="tool",
                                tool_call_id=ctx.parent_tool_call_id,
                                name=m.name,
                                content=json.dumps(new_payload, ensure_ascii=False),
                            )
                            # A restart before the next parent model turn must see
                            # this completion, never its old pause tool receipt.
                            parent_ctx.state.append_transcript(
                                "tool_result", name=m.name,
                                tool_call_id=ctx.parent_tool_call_id,
                                content=parent_ctx.messages[i].content,
                                resumed_from_pause=True,
                                child_run_id=ctx.run_id,
                            )
                            from core.agent_loop import _persist_messages_checkpoint

                            _persist_messages_checkpoint(
                                parent_ctx.state, parent_ctx.messages,
                                turn=parent_ctx.state.hook_state.get("_current_turn", 0),
                            )
                            break
                    # 恢复这件事要**记在父 run 自己身上**（#1083 第 1 条）。
                    # `loop_resume` 在 core/ 里只有 `resume_loop` 一个写点，级联这条路
                    # 不经过它 —— 而平台把 `run.paused` 一律投成 waiting_human，能把它
                    # 改回 running 的只有 run.started / run.resumed / run.retrying。
                    # 于是连续档自动作答之后，父 run 永远停在「Needs your answer」，
                    # 而 worker 里早已没有待答的 pause：**视图说的和事实相反**。
                    # 叶子的答复受理时 `_settle_relays` 已经替它记过了 —— 只记一次。
                    if not parent_ctx.resume_recorded:
                        parent_ctx.resume_recorded = True
                        parent_ctx.state.append_transcript(
                            "loop_resume",
                            pending_tool_call_id=ctx.parent_tool_call_id,
                            response_preview=("子任务回执待核查" if pending else f"子 run {ctx.run_id} 恢复后已收尾"[:200]),
                            recorded_decision=None,
                            cascaded_from_run_id=ctx.run_id,
                        )
                    clear_pause(parent_ctx.run_id)
                    try:
                        (parent_ctx.state.root / "pause_pending.json").unlink(missing_ok=True)
                    except Exception:
                        pass
                    from core.node_continuation import continue_node
                    parent_result = await _resume_owned(parent_ctx, continue_node(
                        parent_ctx.harness, parent_ctx.state,
                        parent_ctx.messages, parent_ctx.llm,
                    ))
                    if parent_result is not None and parent_result.status == "paused":
                        renewed = get_paused_run(parent_ctx.run_id)
                        if (renewed is not None
                                and renewed.parent_run_id == parent_ctx.parent_run_id
                                and not renewed.parent_tool_call_id):
                            renewed.parent_tool_call_id = parent_ctx.parent_tool_call_id
                        _relay_again(parent_ctx.run_id)
                        break  # Drain the newly registered pause in the outer loop.
                    # This parent is now the terminal child of the next edge. Its
                    # relay is not another question: finish its original owner and
                    # propagate its finalized status before choosing any new leaf.
                    ctx, result = parent_ctx, parent_result
                    finalize_current = ctx.state.depth > 0
                    continue
            if ctx.parent_run_id and not ctx.parent_tool_call_id:
                parent_ctx = get_paused_run(ctx.parent_run_id)
                phase = (parent_ctx.pause_event.metadata or {}).get("runtime_phase_parent") if parent_ctx else None
                if isinstance(phase, dict) and phase.get("child_run_id") == ctx.run_id:
                    from core.node_continuation import resume_after_child
                    parent_result = await _resume_owned(parent_ctx, resume_after_child(parent_ctx, ctx.run_id))
                    if parent_result is not None and parent_result.status == "paused":
                        _relay_again(parent_ctx.run_id)
                        break
                    ctx, result = parent_ctx, parent_result
                    finalize_current = ctx.state.depth > 0
                    continue
            # 没有 parent → 这就是顶层 run。完成了记录 final_text，但**不立即退出**：
            # v3.1（审计 高危#13）：run_nodes_parallel 的多个子 run 可能各自 paused
            # —— 以前处理完一条链就 break，其余兄弟永远无人问。现在 drain 到
            # registry 清空为止（get_deepest_paused 返 None 才退出）。
            if result is not None:
                final_text = result.final_text or ""
            break

    return final_text


async def make_scripted_ask(scripted_answers: list[str]) -> AskFn:
    """测试用：返回一个 ask_fn 顺序消费预定义答案。

    用法（pytest 里）：
      ask = await make_scripted_ask(["yes", "ok", "ship it"])
      text = await drive_pause_chain(ask_fn=ask)
    """
    answers = list(scripted_answers)

    async def _ask(pause_event: PauseEvent) -> str:
        if not answers:
            log.warning(
                "Scripted answers exhausted; pause from %s asking %r returning ''",
                pause_event.asking_node_type, pause_event.question[:80],
            )
            return ""
        return answers.pop(0)
    return _ask
