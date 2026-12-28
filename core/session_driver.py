"""会话驱动层 —— CLI 与平台**共用同一份**。

## 为什么有这个模块

内核（agent_loop / executor / pause_driver）两边一直共用，分叉在**会话驱动
层**：`chat.py` 与 `platform_runtime.py` 是平级的两份实现。分叉的代价反复
兑现过：无人值守能力只长在 CLI 那份上，UI 的 autonomous 名不副实；记忆链
的三处 `if 平台: return` 存在三个月没人发现 —— 因为"平台走这条、CLI 走
那条"曾经是常态。

本模块把会话机制收成一份，前端只回答**真正因入口而异**的问题
（见 `SessionFrontend`）。两边真实的差异只有三条：

  1. **谁驱动 pause** —— CLI 有人在进程内 await stdin；平台的人在 HTTP
     那头，pause 必须逃逸出 turn、经 `answer()` 续跑。这是历史上最深的
     一次分叉根因（照抄 CLI 的 undriven_now() 判据会把人正要回答的 pause
     自动答掉 —— 它在平台上恒真）。
  2. **turn 的边界** —— 平台的 RPC 结果带 artifact delta，返回前要等后台
     子节点；CLI 要把提示符还给人，子节点事件异步冒泡。
  3. **事件出口** —— CLI 打屏，平台发 JSONL。

除这三条外**不允许有前端特有的逻辑** —— 新差异先回到这里问"这真的因入口
而异吗"，答不上来就是又在造第二套。

## 分层

  · `run_turn()`     —— 一轮的完整编排（机制）
  · `next_action()`  —— 无人值守续轮策略（读 state → 下一步干什么）
  · `SessionFrontend` —— 前端协议（上面那三个问题）

调用方按返回行事即可，**不许自己再判一次该不该继续** —— 判两次就会分叉，
这个仓库为此付过一个月的代价。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal


class AdditionalPauseRequired(RuntimeError):
    """自动作答链条中途撞上不能自动处理的暂停 —— 整链交回给人。"""


class PausePendingError(RuntimeError):
    """有 pause 挂着、而进程内没人能驱动它 —— 先答完再开新轮。

    只对 `ask_pause is None` 的前端成立：那种前端的 pause 由人从进程外作答
    （平台经 HTTP → answer()），此时开新轮就是两个驱动者抢同一个 pause。
    有进程内驱动者的前端（CLI）不受限 —— 人本来就是唯一驱动者。
    """


class SessionFrontend:
    """一个会话入口需要回答的全部问题。除此之外没有前端特有的逻辑。

    子类只该出现在真正的入口文件里（chat.py 的 REPL、platform_runtime 的
    --serve）。想在这里加第四个属性之前，先回答"这真的因入口而异吗" ——
    答案通常是否：那是该进 run_turn 的机制，写进前端就是下一个
    "机制存在但没接到路径"。
    """

    #: 进程内驱动 pause 的问答函数（拿 PauseEvent 返回答复）。
    #: None = pause 逃逸出 turn，由前端序列化给人、经 resume 路径续跑。
    #: 这正是 pause_driver.drive_pause_chain(ask_fn=…) 已有的注入点 ——
    #: 协议只是把它提到前端声明里，不发明第二条轴。
    ask_pause: Callable[[Any], Awaitable[str]] | None = None

    #: turn 返回前要不要等后台子节点跑完。
    #: 平台 True：RPC 结果带 artifact delta，提前返回=把半成品报给 App Server。
    #: CLI False：提示符要还给人，子节点完成/暂停经 child_event_sink 冒泡。
    waits_for_background: bool = False

    def emit(self, event: str, **fields: Any) -> None:
        """机制事件出口（CLI 打屏 / 平台发 JSONL）。默认丢弃。"""


@dataclass(frozen=True)
class TurnOutcome:
    #: run_loop 的状态词表（completed / paused / cancelled / void）。
    #: paused 只在 pause 逃逸出 turn 时出现（ask_pause=None 的前端）。
    status: str
    #: 用户可见回复；status=paused 时为 ""（文本随 resume 路径产生）。
    reply: str


def can_continue_with_background(state) -> bool:
    """Only the outer research loop owns work beyond an internal RPC turn."""
    import chat
    from core import continuous_research
    return bool(getattr(state, "unattended_submission_id", "") and
                continuous_research.enabled(state) and chat._continuous_running(state))


async def wait_for_background(frontend: SessionFrontend, state) -> None:
    """Join owned background work at a terminal boundary."""
    import asyncio

    from core.cancellation import execution_for, run

    while True:
        background = list(execution_for(state).pending_tasks)
        if not background:
            return
        frontend.emit(
            "background_wait",
            run_id=state.run_id,
            task_count=len(background),
        )
        from core.research_deadline import wall_window, ResearchTimeExpired
        if getattr(state, "research_deadline", None) is None:
            await run(asyncio.gather(*background, return_exceptions=True),
                      where="background_children", state=state)
        else:
            # Expiry releases the observer. Running jobs keep their existing owners.
            try:
                async with wall_window(state, until="deadline_at"):
                    await run(asyncio.wait(background), where="background_children", state=state)
            except ResearchTimeExpired:
                state.append_transcript("research_deadline_background_pending",
                                        task_count=sum(not task.done() for task in background))
                raise



async def auto_resume_pauses() -> tuple[str, str] | None:
    """平台与 CLI 使用同一套决策审核。返回 None 表示仍需把原卡片交给用户。

    无人值守时未授权操作被拒绝，缺失的人工判断按受阻回填，以便寻找其他路线。
    """
    from core import pause_driver
    from core.executor import finalize_run
    from core.pause import get_deepest_paused

    if not pause_driver.AUTO_APPROVE_ENABLED:
        return None

    pending = get_deepest_paused()
    if pending is None:
        return None
    if pause_driver.must_ask_a_person(pending.pause_event) and not pause_driver.unattended():
        return None      # 批量写入 / 外部作业提交 / 只能由人定的：抛回给人

    async def _handoff(_):
        raise AdditionalPauseRequired

    async def _auto(pause_event):
        if pause_driver.uses_independent_review():
            return await pause_driver.resolve_pause_answer(pause_event, _handoff)
        if not pause_driver.AUTO_APPROVE_ENABLED or pause_driver.must_ask_a_person(pause_event):
            raise AdditionalPauseRequired
        return pause_driver.auto_approve_answer(pause_event)

    try:
        final_text = await pause_driver.drive_pause_chain(
            ask_fn=_auto, finalize_fn=finalize_run,
        )
    except AdditionalPauseRequired:
        return None      # 链条里遇到高风险 → 交回给人
    if get_deepest_paused() is not None:
        return None      # 还有没消化掉的（高风险）→ 保持 paused
    return "completed", final_text or ""


# continuous is the legacy, explicit full-grant CLI preset.
AUTONOMY_MODES: tuple[str, ...] = ("assisted", "autonomous", "unattended", "continuous_research", "continuous")


def autonomy_mode(state) -> str:
    """优先读取显式审批档。仅对未记录档位的旧会话按授权类别恢复原有行为。"""
    hook_state = getattr(state, "hook_state", None) or {}
    mode = str(hook_state.get("autonomy_mode") or "")
    if mode in AUTONOMY_MODES:
        return mode
    declared = list(hook_state.get("authorized_risk_classes") or [])
    if "*" in declared:
        return "continuous"
    return "autonomous" if declared else "assisted"


def apply_autonomy(state) -> bool:
    """把当前会话的审批档和明确授权投影到本进程。返回是否使用旧版全授权预设。

    每轮开始以及平台声明变更时立即同步。审批档决定谁能回答问题，类别授权由操作
    账本核对。只有旧版 continuous 兼容预设保留 bypass。自动续轮由 continuous_loop
    单独控制，不更改权限或研究目标。
    """
    from core import pause_driver
    from shared.lib import dangerous_commands as dc

    hook_state = getattr(state, "hook_state", None) or {}
    declared = list(hook_state.get("authorized_risk_classes") or [])
    mode = autonomy_mode(state)
    continuous = mode == "continuous"
    dc.set_preauthorized_categories([] if mode == "assisted" else declared)
    # 这些开关处理实际产生的 pause。日常研究决定由调度器传 action 自行推进；
    # 必须由用户回答的问题仍保留 needs_a_person，高危确认沿用类别授权。
    pause_driver.set_auto_approve(mode != "assisted", 0 if continuous else 5, policy=mode)
    # Explicit grants are checked against each operation. Being away from the
    # keyboard does not grant new permissions or bypass scientific review.
    dc.set_bypass_mode(continuous)
    return continuous


async def run_turn(
    state, harness, messages, llm, user_text: str, *, frontend: SessionFrontend,
    framework_continuation: bool = False,
) -> TurnOutcome:
    """One execution boundary for CLI and RPC, including all waits and cleanup."""
    import asyncio
    import chat
    from core import cancellation
    from core.pause import get_deepest_paused

    apply_autonomy(state)
    if get_deepest_paused() is not None and frontend.ask_pause is None:
        raise PausePendingError("answer the pending pause before starting another turn")
    from core.research_deadline import ResearchTimeExpired, closing, finish_session
    from core.side_effect_contract import end_read_only
    if not framework_continuation and not chat._is_continuous_turn(user_text):
        state.hook_state.pop("_unattended_blockers", None)
        state.hook_state.pop("_unattended_stop", None)
        end_read_only(state, reason="new_user_message")
    execution = cancellation.execution_for(state)
    owns_execution = not execution.started or execution.ended is not None
    if owns_execution:
        execution = cancellation.begin(state)
    try:
        try:
            with cancellation.bind_run(state):
                cancellation.check("session.start")
                if closing(state):
                    raise ResearchTimeExpired()
                result = await chat._run_one_turn_raw(state, harness, messages, llm, user_text,
                    **({"framework_continuation": True} if framework_continuation else {}))
                status = str(result.status or "completed")
                reply = ""
                if status != "paused" or frontend.ask_pause is not None:
                    reply = await chat._post_loop_reply(
                        result, harness, state, messages, llm, ask_pause=frontend.ask_pause,
                    )
                    if status == "paused":
                        blocked = state.hook_state.get("_unattended_stop")
                        status = "incomplete" if blocked else "completed"
                if frontend.waits_for_background:
                    if owns_execution or not can_continue_with_background(state):
                        await wait_for_background(frontend, state)
                    if get_deepest_paused() is not None:
                        status, reply = "paused", ""
                cancellation.check("session.settle")
                if closing(state):
                    raise ResearchTimeExpired()
        except ResearchTimeExpired:
            status, reply = "incomplete", await finish_session(state, messages)
        except (cancellation.RunCancelled, asyncio.CancelledError):
            if not execution.signal:
                raise
            from contextlib import suppress
            with suppress(cancellation.RunCancelled, ResearchTimeExpired):
                await wait_for_background(frontend, state)
            await execution.join_children()
            from core.agent_loop import interrupted_result
            result = interrupted_result(state, messages, where="session.await")
            status = "cancelled"
            reply = await chat._post_loop_reply(result, harness, state, messages, llm)
        if owns_execution:
            checkpoint_session(state, messages, status)
            execution.finish(status)
    except BaseException as exc:
        if owns_execution:
            await fail_execution(state, messages, exc)
        raise
    # CLI and the one-shot bridge own their execution here. A persistent
    # worker owns it outside run_turn and may still resume a pending pause.
    if owns_execution:
        reply = present_reply(state, status, reply)
    return TurnOutcome(status=status, reply=reply)


def present_reply(state, status: str, reply: str) -> str:
    """Append observations once, at the same boundary that owns settlement."""
    from core.closing_manifest import append_to_reply
    from core.coordinator_turn import current
    from core.research_deadline import closing
    from core.side_effect_contract import append_statement

    # A turn may have produced a usable document while a version-specific
    # check is outstanding. Keep the answer and state the actual limitation.
    if status == "incomplete" and current(state).get("cause") == "research_unresolved":
        from core.research_followup import outstanding_work
        note = outstanding_work(state)
        if note and note not in reply:
            reply = (reply.rstrip() + "\n\n" + note).strip()
    reply = append_statement(state, reply)
    if status == "incomplete" and closing(state):
        return reply  # The deadline closeout already includes its own observations.
    return append_to_reply(state, reply)


async def fail_execution(state, messages, error: BaseException) -> None:
    """The execution owner joins children and checkpoints before exposing failure."""
    from contextlib import suppress
    from core import cancellation
    from core.pause import interrupt_pauses
    from core.research_deadline import ResearchTimeExpired

    execution = cancellation.execution_for(state)
    execution.interrupt({"reason": f"execution failed: {type(error).__name__}",
                         "requested_by": "runtime_failure"})
    interrupt_pauses(execution)
    with suppress(cancellation.RunCancelled, ResearchTimeExpired):
        await wait_for_background(SessionFrontend(), state)
    try:
        await execution.join_children()
    except cancellation.ExecutionCleanupError as cleanup_error:
        state.append_transcript("execution_cleanup_failed", error=str(cleanup_error))
    status = "failed" if isinstance(error, Exception) else "interrupted"
    checkpoint_session(state, messages, status)
    execution.finish(status)


def checkpoint_session(state, messages, status: str) -> None:
    """The sole session checkpoint path for normal, interrupted and failed work."""
    from core.conversation_store import save_conversation
    from core.project_workspace import request_completion_checkpoint
    try:
        request_completion_checkpoint(state, status)
    except Exception as exc:
        state.append_transcript("workspace_checkpoint_request_failed", error=str(exc)[:500])
    save_conversation(state, messages)



@dataclass(frozen=True)
class SessionAction:
    kind: Literal["wait", "prompt", "stop"]
    #: kind=prompt 时要发给模型的话
    prompt: str = ""
    #: kind=prompt 时发送前的退避秒数（故障期间别高速烧请求）
    delay_s: float = 0.0
    #: kind=wait 时等到的事件描述（供上层记账/展示）
    waited: dict[str, Any] | None = None
    #: 为什么做这个决定 —— 一律带上，否则事后无法复盘
    reason: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


async def _wait_research_children(state) -> dict | None:
    """Offer independent work immediately. When idle, wait only on live handles.

    Never cancel or recreate a child on timeout. The ordinary dispatch checkpoint
    and the original execution continue to own its results and cancellation.
    """
    import asyncio
    import chat
    from core import continuous_research
    from core.cancellation import execution_for
    from core.pause import active_children, list_paused
    from core.research_deadline import remaining

    execution = execution_for(state)
    tasks = execution.pending_tasks
    if not tasks:
        state._research_background_watch = None
        return None
    # This is purely a local pacing hint. A restored process always gets a turn
    # to inspect its work before waiting, even if an old transcript looks active.
    key = (execution.id, frozenset(t.get_name() for t in tasks),
           chat._continuous_progress_fingerprint(state, include_children=False))
    unchanged = getattr(state, "_research_background_watch", None) == key
    state._research_background_watch = key
    clock = asyncio.get_running_loop().time
    start = clock()
    budget = chat._CHILD_WAIT_DEFAULT_S if unchanged else 0.0
    if unchanged:
        # An unchanged child is not a reason to spend two minutes on each
        # attempt at an independent test. Keep a short, interruptible throttle.
        limit = (chat._FOLLOWUP_BACKOFF_MAX_S if continuous_research.needs_action(state)
                 else chat._CHILD_CHECK_IN_MIN_S)
        budget = min(budget, limit)
    previous_pending = set(state.hook_state.get("_unconfirmed_tool_calls") or ())
    while budget and not (execution.signal or list_paused() or state.hook_state.get("injected_messages")
                          or set(state.hook_state.get("_unconfirmed_tool_calls") or ()) != previous_pending):
        if not chat._continuous_running(state) or not continuous_research.enabled(state):
            break
        goal = getattr(state, "science_goal", None)
        if goal and (goal.halted or goal.needs_refresh):
            break
        timeout = min(chat._CHILD_POLL_S, budget - (clock() - start))
        left = remaining(state)
        if left is not None:
            timeout = min(timeout, left)
        if timeout <= 0:
            break
        done, _ = await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if done or execution.pending_tasks != tasks:
            break
    pending = execution.pending_tasks
    woke = "children_finished" if not pending else (
        "run_state_changed" if not unchanged or pending != tasks else "check_in_elapsed")
    children = [f"{r.node_type}[{r.run_id}]" for r in active_children(state)]
    if pending and not children:
        children = [f"{len(pending)} 项后台任务"]
    summary = dict(waited_seconds=round(clock() - start, 1), budget_seconds=budget, woke_on=woke,
                   children=children, task_count=len(pending), check_in_set_by_agent=False)
    state.append_transcript("continuous_child_wait", **summary)
    return summary


async def next_action(
    state,
    reply: str,
    *,
    reason: str,
    allow_child_wait: bool = True,
) -> SessionAction:
    """决定下一轮。所有委托使用同一套续办规则。

    顺序刻意如此（每一步都是事故换来的）：

    1. **有 pause 挂着就不抢方向盘** —— 除非一个有人管的都没有。抢了会造出
       第二个控制平面（false-PROCEED 事故的第一环）。
    2. **先机械等子节点，再算提示词** —— 醒来时进度指纹已经变了，stall 计数
       和"一字不差重复"检测拿到的是等待**之后**的世界。反过来的话，那两个
       症状层检测会咬到忙等自己的尾巴（E2E-4：writing 其实 5 分钟就跑完了，
       项目却空转 21.9 小时）。
    3. 持续科研只在没有独立进展时短等在途任务；其他档沿用本轮声明的复查间隔。
    """
    import chat as _chat        # 策略实现暂借 chat 的既有实现，逐步搬空

    from core.research_deadline import closing
    if closing(state):
        return SessionAction(kind="stop", reason="research_deadline")
    if not _chat._continuous_running(state):
        return SessionAction(kind="stop", reason="continuous_not_running")
    from core import continuous_research
    if state.hook_state.get("_unconfirmed_tool_calls") and not continuous_research.enabled(state):
        return SessionAction(kind="stop", reason="unconfirmed_tool_outcome")
    if not continuous_research.enabled(state) and (detail := state.hook_state.get("_unattended_stop")):
        return SessionAction(kind="stop", reason="unattended_blocker", extra={"detail": detail})
    goal = getattr(state, "science_goal", None)
    if goal and goal.halted:
        return SessionAction(kind="stop", reason="science_goal_inactive")

    # 0) 有没有东西可续。连续档续的是**已经开始的研究**；项目里还什么都没有时，
    #    研究什么要等用户说 —— 这时续一轮就是替用户开题（2026-10-30 node20：
    #    一句「你好」被续成了三小时的硬碳储钠课题）。不是停机：阶段不动，用户一给
    #    目标、调度器一起节点，下一轮照常续。放在最前面：不该为一个不会发生的
    #    续轮去等后台的 dreaming。判据与 `_continuous_followup` 里的是同一个函数。
    nothing = _chat._nothing_to_continue(state)
    if nothing:
        return SessionAction(kind="stop", reason="no_research_yet",
                             extra={"phase": "running", "detail": nothing})

    # 1) pause 归属
    from core.pause import list_paused
    from core.pause_driver import resolve_orphan_pauses, undriven_now

    if list_paused():
        orphans = undriven_now()
        if not orphans:
            return SessionAction(kind="stop", reason="live_pause_pending")
        if not await resolve_orphan_pauses(state, orphans):
            # 没人管、又只能由人本人答（`needs_a_person`）—— 等人，不续轮。
            return SessionAction(kind="stop", reason="waiting_for_a_person")

    # 3) 先等，后算
    waited = None
    if allow_child_wait:
        if continuous_research.enabled(state):
            waited = await _wait_research_children(state)
        else:
            waited = await _chat._wait_for_child_progress(state)
        if closing(state):
            return SessionAction(kind="stop", reason="research_deadline")
        if not _chat._continuous_running(state):
            return SessionAction(kind="stop", reason="stopped_while_waiting")
        if waited and continuous_research.enabled(state):
            if state.execution.signal:
                return SessionAction(kind="stop", reason="stopped_while_waiting")
            if list_paused():
                # A child may have raised a decision while we waited.
                return await next_action(state, reply, reason=reason, allow_child_wait=False)

    if goal and goal.halted:
        return SessionAction(kind="stop", reason="science_goal_inactive")
    if goal and goal.needs_refresh:
        return SessionAction(kind="prompt", reason="science_goal_amended",
                             prompt="有新的用户输入，核对最新要求后再行动。")
    prompt, delay = _chat._continuous_followup(state, reply, reason=reason)
    if prompt is None:
        # 原来这里只回一个 `followup_declined` —— 一个**不含任何内容**的标签。
        # 六种停机（complete / no_delta_repeat / stall_livelock / repeated_turn_errors
        # / repeated_producing_failure / system_node_pingpong）在这个出口全被压成
        # 同一个词，而真正的理由就在 hook_state 里躺着没人取。上层（含平台）拿到
        # 它只能说"循环停了"，说不出为什么 —— yuankk 那次从 8:30 起没有新迭代，
        # 界面上什么也没有，根子有一半在这个字上。
        phase = str(state.hook_state.get("continuous_phase") or "")
        detail = str(state.hook_state.get("continuous_abort_reason") or "")
        return SessionAction(
            kind="stop",
            reason=("current_request_complete" if phase == "complete" else "loop_aborted"),
            waited=waited,
            extra={"phase": phase, "detail": detail},
        )

    # 空轮重放 sentinel 靠**逐字节等值**识别，任何装饰都会破坏驻定性。
    # 下面两处装饰是**前置**的，会把 `_CONTINUOUS_INTERNAL_PREFIX` 挤离句首 ——
    # `_is_continuous_turn` 因此按"哨兵在不在"判、不看位置（issue #744）。
    # 要加新装饰随意，**别让哨兵从文本里消失**。
    skip_delay = False
    if prompt != _chat._VOID_RETRY_PROMPT:
        if continuous_research.enabled(state) and state.hook_state.get("_unconfirmed_tool_calls"):
            from core.research_isolation import NOTICE
            prompt += "\n" + NOTICE
        if waited and continuous_research.enabled(state):
            prompt = f"{_chat._child_wait_note(waited, ongoing=True)}\n\n{prompt}"
            skip_delay = True  # no second idle backoff after a real child wait
        elif waited:
            prompt = f"{_chat._child_wait_note(waited)}\n\n{prompt}"
        pending_note = state.hook_state.pop("continuous_check_in_note", None)
        if pending_note:
            prompt = f"⚠️ {pending_note}\n\n{prompt}"
            skip_delay = True

    # 停靠的理由归停靠，不归上一轮（#1083 第 3 条）。
    #
    # `reason` 这个入参是**上一轮怎么结束的**（"completed"）。它一路带到
    # `worker_parked.why`，于是「因 blocked 停靠、30 分钟后复查」在公开事件上
    # 写着 `why="completed"`。理由字段说反话比没有理由更坏：读的人据此去查一个
    # 不存在的完成。这一轮真的是去停靠的话，理由就该是停靠的理由。
    park = state.hook_state.get("continuous_park")
    if isinstance(park, dict) and park.get("reason"):
        return SessionAction(
            kind="prompt",
            prompt=prompt,
            delay_s=0.0 if skip_delay else float(delay or 0.0),
            waited=waited,
            reason=f"parked_{park['reason']}",
            extra={k: v for k, v in park.items() if k != "stated"},
        )
    return SessionAction(
        kind="prompt",
        prompt=prompt,
        delay_s=0.0 if skip_delay else float(delay or 0.0),
        waited=waited,
        reason=reason,
    )
