"""ScienceMate terminal UI. Run with python -m cli --project PROJECT."""

from __future__ import annotations

import argparse
import asyncio
import atexit
import json
import logging
import os
import sys
import threading
from pathlib import Path

import chat as runtime
from core.naming import canonical_node_type
from shared.lib.event_loop import run as run_async
from shared.tools.mcp_loader import load_mcp_servers, stop_mcp_servers

from . import commands, terminal
from . import input as input_io


def _show_progress(state, tool_name: str, args: dict) -> None:
    # Tool arguments can contain a node's entire question or plan. Only the
    # dispatcher needs arguments to identify its targets in the activity line.
    dispatch = tool_name in ("run_node", "run_nodes_parallel")
    terminal._print_progress(state, tool_name, args if dispatch else {})


def _show_child_status(event: dict) -> None:
    node = canonical_node_type(event.get("node_type", "?"))
    label = f"后台 {node}"
    if event.get("kind") == "paused":
        terminal.note_activity(f"{label} 等待输入")
        terminal._print_speaker(
            label,
            f"⏸ [{event.get('run_id', '')}] 在等你输入：{event.get('question') or ''}\n"
            f"   用 /answer <你的答复> 直接回给它。",
        )
    elif event.get("kind") == "completed":
        # The callback signals that the worker returned, including on blockers.
        status = {
            "completed": "已完成", "incomplete": "未完成", "blocked": "受阻",
            "interrupted": "已中断", "failed": "失败", "cancelled": "已取消",
        }.get(event.get("status"), "状态未确认")
        terminal.note_activity(f"{label} {status}")
        fields = [status]
        if event.get("turns") is not None:
            fields.append(f"{event['turns']} 轮")
        if event.get("imported"):
            fields.append(f"已导入 {len(event['imported'])} 项产出")
        terminal._print_speaker(label, " · ".join(fields))
    else:
        terminal.note_activity(f"{label} 失败")
        terminal._print_speaker(label, f"❌ 失败：{event.get('error', '?')}")


class _CoordinatorStream:
    """One header per user turn, one echo check per model response."""

    def __init__(self) -> None:
        self.header_shown = False
        self.parts: list[str] = []
        self.last_response = ""

    def __call__(self, delta: str | None) -> None:
        if delta is None:
            self.last_response = "".join(self.parts)
            self.parts.clear()
            terminal._stream_end()
            return
        header = None
        if not self.header_shown:
            header = f"\n{terminal._orchestrator_header()}"
            self.header_shown = True
        self.parts.append(delta)
        terminal._stream_write(delta, header=header)

    def finish(self, reply: str) -> None:
        # A correction can be a substring of a previous, superseded statement.
        if reply and terminal._norm_text(reply) == terminal._norm_text(self.last_response):
            terminal._emit_above_prompt("")
        else:
            terminal._print_reply(reply)


def _maybe_start_dreaming(state, llm, chat_state):
    task = getattr(state, "_dreaming_task", None)
    if (os.getenv("HARNESS_AUTO_DREAMING") != "1" or not state.project_id
            or not getattr(state, "_research_dispatched", False)
            or getattr(state, "_dreaming_skipped", False)
            or getattr(state, "_dreaming_attempted", False)
            or (task is not None and not task.done())):
        return task
    state._dreaming_task = asyncio.create_task(
        runtime._run_dreaming_background(state, llm, state.project_id, chat_state=chat_state)
    )
    return state._dreaming_task


async def _run_repl() -> int:
    input_io.enable_line_editing()
    # dotenv is a terminal convenience.  The App Server imports this module
    # with credentials supplied only to its isolated Worker process.
    from dotenv import load_dotenv

    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--project",
        "--project-id",
        dest="project_id",
        default=None,
        help="项目 id（决定 memory + KB 持久化目录 + 对话续连）。",
    )
    parser.add_argument(
        "--session",
        dest="session_id",
        default=None,
        help="会话 id。指定后 CLI 在该项目下开一个自己的 Git "
        "worktree（分支 session/<id>），与 UI 正在跑的会话"
        "并行且互不抢写道。不指定则直接用项目主工作区。",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="run-local 状态目录。默认 STATE_DIR 环境变量；否则 ~/.harness-framework/runs/。",
    )
    parser.add_argument("--mcp-config", type=Path, default=Path("mcp_servers.yaml"))
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument(
        "--autonomy",
        choices=tuple(runtime.AUTONOMY_SCOPES),
        default=None,
        help="审批模式。assisted=关键决策询问；autonomous=独立审核，必要时询问；"
        "unattended=不等待人工答复，不新增授权；continuous_research=持续科研，交付后自动迭代；continuous=旧版全类别预授权。"
        "REPL 中可用 /autonomy 切换。"
        "不给则沿用这个会话上次的声明。",
    )
    parser.add_argument(
        "--require-research-target", action="store_true",
        help="持续科研中，整稿须覆盖提前绑定的核心问题。仅与 --autonomy continuous_research 一起指定。",
    )
    parser.add_argument(
        "--continuous",
        action="store_true",
        help="自动续轮。未指定 --autonomy 时使用 unattended，不会授予额外权限。",
    )
    parser.add_argument(
        "--task-file",
        type=Path,
        default=None,
        help="非交互单次运行：从文件读取任务提示，跑完后按终态退出"
        "（0=complete，1=failed，3=blocked/needs_human_input），不阻塞 stdin。",
    )
    parser.add_argument(
        "--workdir",
        type=Path,
        default=None,
        help="显式指定可写工作目录（挂入沙箱可写根目录）。",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="非交互模式下以结构化 JSON 输出最终结果到 stdout。",
    )
    args = parser.parse_args()
    if args.require_research_target and args.autonomy != "continuous_research":
        parser.error("--require-research-target requires --autonomy continuous_research")
    if args.autonomy == "continuous_research":
        args.continuous = True

    # 抓终端快照（在任何 input()/readline 动 TTY 之前）+ 注册 atexit 复原：
    # 保证 /exit / Ctrl-C / 异常退出后终端都能回到 canon+echo（见文件顶部注释）。
    _saved_term = terminal._save_terminal_state()
    if _saved_term:
        atexit.register(terminal._restore_terminal_state, _saved_term)

    load_dotenv()

    # v0.8: 项目嵌套 runs。有 project_id → projects/<id>/runs/；无 → runs_anon/
    # --state-dir 覆盖仍尊重（fixtures / 单测 / 离线 debug 用）
    from core.paths import runs_parent

    if args.state_dir is not None:
        base_dir = args.state_dir
    elif os.getenv("STATE_DIR"):
        # [deprecated] STATE_DIR env var：v0.8 起仅 backward-compat；旧 ./output/
        # 用 STATE_DIR 重定向走老 flat 布局。新装别用，走 runs_parent 项目嵌套。
        base_dir = Path(os.getenv("STATE_DIR"))
    else:
        base_dir = runs_parent(args.project_id)
    base_dir.mkdir(parents=True, exist_ok=True)

    # ── Project Git 工作区（v2.1 现行架构）────────────────────────────────
    # 平台入口一直传这个参数，CLI 入口一直没传 —— 于是全仓 70+ 处
    # `if state.project_worktree is not None:` 在 CLI 下永远走 else 分支。
    # 那些 else 是 v1 遗留，而两条路只有一条被维护：实测同一套代码，CLI 项目
    # 攒下 87 条记忆，平台项目一条都没有（记忆的持久化写在 else 里，if 那边只
    # "报给 orchestration" 就返回了）。
    #
    # 让 CLI 也绑，两件事同时成立：CLI 用上现行架构，那些 else 分支变成可删的
    # 死代码 —— 而不是永远要给每个断点补一个"平台分支"。
    project_worktree = None
    if args.project_id:
        from core.project_bootstrap import (
            ProjectBootstrapError,
            ensure_project_worktree,
            open_session_worktree,
        )

        try:
            if args.session_id:
                # 一个入口 = 一个 session。UI 已经是这么工作的（每个 Session
                # 一个 worktree + session/<id> 分支），CLI 用同一套约定接入，
                # 于是"同一个项目、两个入口"成立而不互相抢 Git 写道。
                project_worktree = open_session_worktree(args.project_id, args.session_id)
            else:
                project_worktree = ensure_project_worktree(args.project_id)
        except ProjectBootstrapError as exc:
            # 建不出工作区不该让人进不去项目 —— 但也绝不能静默降级到旧路径，
            # 那会变成"看起来在跑，记忆却存不下"。说清楚再继续。
            print(f"⚠️  无法准备 Project 工作区，本次以旧模式运行：{exc}")

    state = runtime._make_or_load_orchestrator_state(
        args.project_id,
        base_dir,
        session_id=args.session_id,
        project_worktree=project_worktree,
    )
    if args.workdir is not None:
        resolved_workdir = args.workdir.expanduser().resolve()
        resolved_workdir.mkdir(parents=True, exist_ok=True)
        state.hook_state["_cli_workdir"] = str(resolved_workdir)
        if project_worktree is None:
            state.workspace_root = resolved_workdir

    # 会话锁：同 project 双开会互相覆盖 conversation.json，直接拒绝第二个实例
    if not runtime._acquire_session_lock(state):
        print(
            f"⛔ 项目 {args.project_id or '(anon)'} 已有一个 chat.py 实例在跑"
            f"（锁：{state.root / '.chat.lock'}）。\n"
            "   双开会互相覆盖对话历史。请用那个实例，或先退出它。"
        )
        return 2

    # ── 日志全部进文件，终端只留对话流（2026-07-08 UX 重整）──────────────
    # 之前 numexpr/torch/embeddings/子节点 runtime_trace 全刷进聊天终端，
    # `你 ›` 提示符被日志埋掉、对话没法读。现在：文件收全量（chat.log），
    # 终端只透 ERROR。--verbose 恢复旧行为（终端全量 + 文件）。
    log_path = state.root / "chat.log"
    _fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    _fh = logging.FileHandler(log_path, encoding="utf-8")
    _fh.setFormatter(_fmt)
    _fh.setLevel(logging.DEBUG if args.verbose else logging.INFO)
    _ch = logging.StreamHandler()
    _ch.setFormatter(_fmt)
    _ch.setLevel(logging.DEBUG if args.verbose else logging.ERROR)
    _root = logging.getLogger()
    _root.handlers.clear()
    _root.addHandler(_fh)
    _root.addHandler(_ch)
    _root.setLevel(logging.DEBUG if args.verbose else logging.INFO)
    for noisy in ("httpcore", "httpx"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if not args.verbose:
        # torch 等库用 warnings 模块直写 stderr（不走 logging），一并静音
        import warnings as _warnings

        _warnings.filterwarnings("ignore", category=FutureWarning)

    runtime.bootstrap()

    # P1-8：注册 live 进度回调（turn 进行中每个工具调用打一行 dim 摘要）
    runtime._agent_loop.set_progress_sink(_show_progress)

    # 档位不在这里施加 —— 声明还在磁盘上（conversation load 之后才在手上），
    # 而开关是声明的投影，不能先于声明存在。施加点见下面 load 之后那一段。
    harness = runtime.load_harness("_orchestrator")
    llm = runtime.LLMClient()

    # 续连或冷启动
    existing = runtime._load_conversation(state)
    is_continue = existing is not None
    if is_continue:
        messages = existing
        from shared.tools.run_node import recover_interrupted_decision_actions

        recover_interrupted_decision_actions(state)
    else:
        messages = runtime.build_messages(harness, state, node_inputs={})

    protocol_repairs = runtime._repair_message_tool_protocol(messages)
    if protocol_repairs:
        state.append_transcript(
            "conversation_protocol_repaired",
            repairs=protocol_repairs,
            source="session_start",
        )

    # conversation load 会恢复 hook_state，所以 continuous 必须在 load 之后重放。
    # CLI 显式传 flag = 无论上次 phase 是 complete/blocked 都重新启动；仅靠持久化
    # 恢复时则保留 phase（crash 中断的 running 会自动续，已 complete 不会复活）。
    # 档位先施加（它是"怎么跑"的真相源；持久化的声明在 load 之后才在手上），
    # 再决定续轮。--continuous 是用户在自己终端里说的"一路跑到底"，两件事都要。
    # 没给 flag 就沿用这个会话上次的声明 —— 施加这一步永远要做，因为进程刚起来
    # 时那三个开关是环境变量的默认值，不是这个会话的档位。
    if args.autonomy or args.continuous:
        runtime._set_autonomy_mode(state, args.autonomy or "unattended")
    else:
        from core.session_driver import apply_autonomy
        apply_autonomy(state)
    if args.require_research_target:
        from core.research_target import REQUIRED
        state.hook_state[REQUIRED] = True
    persisted_loop = runtime._continuous_loop(state)
    if args.continuous:
        runtime._set_continuous_loop(state, True, reset_phase=True)
    elif persisted_loop:
        runtime._set_continuous_loop(state, True, reset_phase=False)

    if args.continuous:
        print(f"♾️  --continuous：自动续轮已开启，档位 = {runtime._autonomy_label(state)}。")

    state.append_transcript("chat_session_start", project_id=args.project_id)

    terminal._print_startup_banner(
        run_id=state.run_id,
        project_id=args.project_id,
        is_continue=is_continue,
        n_messages=len(messages),
        model=os.getenv("LLM_MODEL", "?"),
        dreaming_line=None,
    )
    if not args.verbose:
        print(
            terminal._dim(f"   日志 → {log_path}（终端只显示对话；--verbose 恢复全量日志）") + "\n"
        )
    terminal.warn_piped_stdout()

    # curator 退出 post-producing flow 后（wangd 2026-08-19），"上次会话留了 N 条
    # 待整合 KB"这条提醒随之删除 —— 它提醒的是一个不再存在的欠账：curator 是按需
    # 调取的后台节点，没跑过它不构成"欠着"。

    # 崩溃遗留 run surfacing（R0-c）：上次进程死在半路的 run 不能静默消失 ——
    # 提示用户 + 注入给模型（用户问起时模型知道有这回事、能提议重跑/收尾）。
    orphans = runtime._scan_orphaned_runs(
        base_dir, state.run_id, project_id=args.project_id
    )
    if orphans:
        print(terminal._amber(f"⚠️  发现 {len(orphans)} 个上次会话中断遗留的 run："))
        for o in orphans[:5]:
            kind_txt = "崩溃时正等人工答复" if o["kind"] == "paused_orphan" else "跑到一半进程退出"
            print(terminal._dim(f"     - {o['run_id']}（{kind_txt}）"))
        print(terminal._dim("   跟 orchestrator 说「处理一下遗留的 run」可让它检查/重跑。") + "\n")
        # 无人值守（continuous）时没人会"问起" —— 指令必须是主动的，否则
        # 遗留 run 只是被报了一嗓子就永远躺在那儿（E2E-5b 实测：重启留下的
        # 两个在飞 experiment 孤儿挂了 3+ 小时没人管）。
        _orphan_list = "; ".join(f"{o['run_id']}({o['kind']})" for o in orphans[:5])
        if runtime._continuous_running(state):
            _orphan_instr = (
                "**你现在就处理它们**（这是本轮的第一优先级）：逐个读 state_dir "
                "下的 transcript 判断进度 —— 已实质完成的按其产物收尾入账；跑了"
                "一半的评估要不要重跑（结合它已花的成本）；不值得续的明确放弃并"
                "说明理由。不要假装它们不存在。"
            )
        else:
            _orphan_instr = (
                "用户若问起或要求处理：读对应 state_dir 下的 summary/transcript "
                "判断进度，提议重跑或收尾；不要假装它们不存在。"
            )
        state.hook_state.setdefault("injected_messages", []).append(
            {
                "content": (
                    f"[启动检查] 发现 {len(orphans)} 个上次会话中断遗留的 "
                    f"run：{_orphan_list}。{_orphan_instr}"
                ),
                "source": "startup_orphan_scan",
            }
        )

    # 在首次核对前就说明当前模式如何处理旧动作。
    gate_calls = terminal.list_unconfirmed_calls(state, messages)
    terminal.track_execution_gate(gate_calls, state=state)
    if gate_calls:
        print(terminal.execution_gate_notice(gate_calls))
        print()

    mcp_clients = await load_mcp_servers(args.mcp_config)

    chat_state = runtime.ChatState()
    if args.task_file is not None:
        return await _run_non_interactive_task(
            args=args,
            state=state,
            harness=harness,
            llm=llm,
            messages=messages,
            chat_state=chat_state,
            mcp_clients=mcp_clients,
            saved_term=_saved_term,
        )

    threading.Thread(
        target=input_io._stdin_listener,
        args=(asyncio.get_running_loop(), chat_state.input_queue),
        daemon=True,
    ).start()
    # 续连项目在 continuous=running 时无需等人再敲一句“继续”。冷启动项目尚无
    # objective，仍等第一条真实 user prompt；那一轮**起了研究**之后才自动续 ——
    # 第一句话不一定是目标（「你好」），见 `_nothing_to_continue`。
    if is_continue and runtime._continuous_running(state):
        boot_prompt, _ = runtime._continuous_followup(
            state, "", reason="session_start"
        )
        if boot_prompt:
            chat_state.input_queue.put_nowait(boot_prompt)
    terminal._PROMPT_LIVE["on"] = True  # 此后底部输入行归线程；输出走 _emit_above_prompt
    _real_stderr = sys.stderr
    sys.stderr = terminal._PromptSafeStderr(_real_stderr)  # 接管裸 print(file=sys.stderr)，见类注释

    # R1：后台子节点事件（完成/暂停/失败）即时打印（_print_speaker 会重画提示符）
    def _on_child_event(ev: dict) -> None:
        kind = ev.get("kind")
        _show_child_status(ev)

        # background run 完成后 parent 没有天然新 user turn。continuous 模式在
        # idle 时机械唤醒；若 parent 正在跑，它自己会消费 child event，不重复排队。
        if (
            kind in ("completed", "failed")
            and runtime._continuous_running(state)
            and not chat_state.turn_running.is_set()
            and chat_state.input_queue.empty()
        ):
            prompt, _ = runtime._continuous_followup(
                state,
                "",
                reason=f"background_{kind}",
            )
            if prompt:
                chat_state.input_queue.put_nowait(prompt)

    from shared.tools.run_node import set_child_event_sink

    set_child_event_sink(_on_child_event)

    # 推理阶段可见化（issue #166）：思考期间不再全黑。走独立通道，不碰
    # header_shown —— 思考指示不算"回复已开始"，正文来了照样打 header。
    llm.stream_reasoning_display = terminal._reasoning_display


    # Full sweeps have separate explicit operator consent and run at most once
    # after project work. The shared incremental scheduler lives in chat.py.
    dreaming_task: asyncio.Task | None = None

    try:
        # 心跳间隔：turn / dreaming 期间定期刷「仍在工作」，避免长时间静默像卡死。
        try:
            heartbeat_s = max(5.0, float(os.getenv("CLI_HEARTBEAT_S") or "10"))
        except ValueError:
            heartbeat_s = 10.0
        # 回合外：最近多久内的子节点进度仍算「后台在工作」
        try:
            bg_active_s = max(heartbeat_s, float(os.getenv("CLI_BG_ACTIVE_S") or "120"))
        except ValueError:
            bg_active_s = 120.0
        last_idle_heartbeat_at = 0.0

        def _idle_needs_heartbeat() -> str | None:
            """闲置等输入时，若 dreaming 或后台子节点刚有活动，继续刷心跳。"""
            if dreaming_task is not None and not dreaming_task.done():
                return "dreaming"
            silence = terminal.activity_silence_s()
            label = terminal._ACTIVITY.get("label") or ""
            if (
                silence is not None
                and silence < bg_active_s
                and (
                    "子节点" in label
                    or label.startswith("后台 ")
                    or "起子节点" in label
                )
            ):
                return "background"
            return None

        while True:
            # 提示符由 stdin 线程的 input(_USER_PROMPT_RL) 持有并显示（不再主协程
            # 单独 print）——这样退格受 readline 保护，不会抹掉 `你 ›`。
            # dreaming / 后台子节点仍活跃时：边等输入边心跳，避免「你 ›」干等像卡死。
            idle_kind = _idle_needs_heartbeat()
            if idle_kind is not None:
                next_input_task = asyncio.create_task(chat_state.input_queue.get())
                tick = asyncio.create_task(asyncio.sleep(heartbeat_s))
                done, pending = await asyncio.wait(
                    [next_input_task, tick],
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for t in pending:
                    t.cancel()
                    try:
                        await t
                    except (asyncio.CancelledError, Exception):
                        pass
                if tick in done and next_input_task not in done:
                    if dreaming_task is not None and dreaming_task.done() and idle_kind == "dreaming":
                        terminal.note_activity("后台记忆整理结束")
                    else:
                        now = asyncio.get_running_loop().time()
                        if now - last_idle_heartbeat_at >= heartbeat_s * 0.9:
                            terminal._emit_above_prompt(
                                terminal.working_heartbeat(kind=idle_kind)
                            )
                            last_idle_heartbeat_at = now
                    continue
                user_text = next_input_task.result()
            else:
                user_text = await chat_state.input_queue.get()
            user_text = user_text.strip()
            if not user_text:
                continue

            is_continuous_turn = runtime._is_continuous_turn(user_text)

            if user_text in ("/exit", "/quit"):
                break
            if commands._is_slash_command(user_text):
                wants_exit = await commands._handle_slash(user_text, state, messages)
                if wants_exit:
                    break
                if state.hook_state.pop("continuous_kick_requested", False):
                    prompt, _ = runtime._continuous_followup(
                        state,
                        "",
                        reason="manual_enable",
                    )
                    if prompt:
                        chat_state.input_queue.put_nowait(prompt)
                runtime._save_conversation(state, messages)
                continue

            # continuous 已完成/blocked 后，新的真实 user 消息代表新目标或明确恢复；
            # 框架内部续轮不重置 phase。
            if runtime._continuous_loop(state) and not is_continuous_turn:
                state.hook_state["continuous_phase"] = "running"
                state.hook_state["continuous_no_progress_turns"] = 0
                state.hook_state["continuous_error_turns"] = 0

            # 普通 user message → 起 orchestrator 一轮 task
            chat_state.turn_running.set()
            # Child clients have their own streams. Only the coordinator speaks here.
            turn_stream = _CoordinatorStream()
            llm.stream_display = turn_stream
            # 忙碌提示（在提示符上方）：一轮可能几分钟且中途打印子节点/后台信息。
            terminal.mark_turn_started()
            terminal._emit_above_prompt(
                terminal._dim("⏳ 处理中…（直接输入=中途插话，/stop 停止本轮）")
            )
            turn_task = asyncio.create_task(
                runtime._run_one_turn(state, harness, messages, llm, user_text, chat_state)
            )

            # 心跳 + 无进度告警：子节点/工具长时间无新行时，定期刷「仍在工作」，
            # 避免界面静默像卡死。只提示、不杀进程。CLI_HEARTBEAT_S / CLI_STALL_WARN_S。
            try:
                stall_warn_s = max(heartbeat_s, float(os.getenv("CLI_STALL_WARN_S") or "180"))
            except ValueError:
                stall_warn_s = 180.0
            last_stall_emit_at = 0.0
            last_heartbeat_emit_at = 0.0
            try:
                gate_warn_s = max(heartbeat_s, float(os.getenv("CLI_GATE_WARN_S") or "30"))
            except ValueError:
                gate_warn_s = 30.0

            # turn 跑的时候同时监听 user 中途打断 + 工作心跳
            while not turn_task.done():
                next_input_task = asyncio.create_task(chat_state.input_queue.get())
                pulse_task = asyncio.create_task(asyncio.sleep(heartbeat_s))
                done, pending = await asyncio.wait(
                    [turn_task, next_input_task, pulse_task],
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for t in pending:
                    if t is not turn_task:
                        t.cancel()
                        try:
                            await t
                        except (asyncio.CancelledError, Exception):
                            pass
                if next_input_task in done:
                    interrupt = next_input_task.result().strip()
                    if not interrupt:
                        continue
                    # 模式判断：
                    #   1) child 已 pause（pause_driver 在等答复）→ 路由到 pause_answer_queue
                    #   2) child 正在跑（active 未 pause）→ 跑 orchestrator interrupt 决策
                    #   3) /exit 等命令在 turn 跑中暂不支持（提示即可）
                    if interrupt in ("/exit", "/quit"):
                        terminal._emit_above_prompt(
                            "（请等当前 turn 跑完再退出；先 /stop 可尽快结束本轮；"
                            "或按 Ctrl-C 强制）"
                        )
                        continue
                    if interrupt in ("/stop", "/abort"):
                        # 🛑 panic button：kill orchestrator 本轮 + 全部 active child
                        runtime._do_panic_stop(state, chat_state)
                        continue
                    if commands._is_slash_command(interrupt):
                        # 安全子集允许 mid-turn 执行（实测痛点：child 连环撞高危
                        # 确认时最需要切 /autonomy continuous，却被一刀切拒掉）。这些命令只改
                        # 进程级开关 / hook_state / 只读查询，不碰正在运行的
                        # messages。/reset（清 messages）、/undo（agent 可能正在
                        # 改 artifact）仍禁——真正有并发冲突的只有它们。
                        if commands._midturn_slash_allowed(interrupt):
                            previous_mode = state.hook_state.get("autonomy_mode")
                            await commands._handle_slash(interrupt, state, messages)
                            if previous_mode != state.hook_state.get("autonomy_mode"):
                                chat_state.recheck_pending()
                        else:
                            terminal._emit_above_prompt(
                                f"（{interrupt}：turn 跑中不支持。可用："
                                f"{' '.join(commands._MIDTURN_SAFE_SLASH)}；/stop 停止本轮）"
                            )
                        continue
                    if chat_state.paused.is_set():
                        # 路由给 pause driver
                        await chat_state.pause_answer_queue.put(interrupt)
                    else:
                        # interrupt 模式：先给即时回执（决策 LLM 要跑几秒，
                        # 没回执 user 会以为输入被吞了）
                        terminal._emit_above_prompt(
                            terminal._dim(
                                "（本轮仍在进行——你的输入已转为中途插话，"
                                "orchestrator 正在决定如何处理…）"
                            )
                        )
                        try:
                            await runtime._handle_interrupt(
                                state, harness, llm, interrupt, chat_state=chat_state
                            )
                        except Exception as e:
                            terminal._emit_above_prompt(
                                f"[ERROR interrupt 失败] {type(e).__name__}: {e}"
                            )
                            logging.exception("interrupt handling error")
                elif pulse_task in done and turn_task not in done:
                    silence = terminal.activity_silence_s()
                    now = asyncio.get_running_loop().time()
                    # 闸锁着时优先刷【阻塞】——「仍在工作」会误导成还在算。
                    gated = terminal.emit_execution_gate_notice(
                        state, messages, min_interval_s=gate_warn_s
                    )
                    if gated:
                        last_heartbeat_emit_at = now
                    elif now - last_heartbeat_emit_at >= heartbeat_s * 0.9:
                        terminal._emit_above_prompt(terminal.working_heartbeat(kind="turn"))
                        last_heartbeat_emit_at = now
                    if (
                        not gated
                        and silence is not None
                        and silence >= stall_warn_s
                        and (now - last_stall_emit_at) >= stall_warn_s
                    ):
                        terminal._emit_above_prompt(terminal.stall_notice(silence))
                        last_stall_emit_at = now
                else:
                    # turn_task 完成（或与其它任务同时完成）：收尾由循环条件退出
                    pass

            chat_state.turn_running.clear()
            terminal._stream_end()  # 收束任何未收尾的流式段

            # 拿结果
            try:
                reply = turn_task.result()
            except Exception as e:
                terminal._emit_above_prompt(
                    f"\n[ERROR] orchestrator 跑挂了：{type(e).__name__}: {e}"
                )
                logging.exception("agent_loop error")
                err_text = str(e).lower()
                if ("tool_calls" in err_text and "tool messages" in err_text) or (
                    "tool_call_id" in err_text and "invalid" in err_text
                ):
                    repaired = runtime._repair_message_tool_protocol(messages)
                    if repaired:
                        state.append_transcript(
                            "conversation_protocol_repaired",
                            repairs=repaired,
                            source="turn_error",
                        )
                        terminal._emit_above_prompt(
                            terminal._amber(
                                f"♻️ 已修复 {repaired} 条中断遗留的 tool-call 协议，"
                                "continuous 将自动重试。"
                            )
                        )
                terminal.emit_execution_gate_notice(state, messages, force=True)
                await runtime._queue_continuous_followup(state, chat_state, "", reason="turn_error")
                runtime._save_conversation(state, messages)
                continue

            # ── 空轮：不当"回答"处理 ──────────────────────────────────────
            # run_loop 已回滚（messages 与轮初逐字节相同）。continuous 下安排
            # 驻定重放；非 continuous 下正常显示诊断文案（用户在场，自己决定）。
            void_info = state.hook_state.pop("_void_turn_final", None)
            if void_info and runtime._continuous_loop(state):
                terminal._emit_above_prompt(
                    terminal._amber(
                        f"⚠️ 模型空响应（prompt≈{void_info.get('prompt_tokens')}tk，"
                        f"loop 内已重试 {void_info.get('retries')} 次）——上下文已回滚，"
                        "退避后原样重放。"
                    )
                )
                terminal.emit_execution_gate_notice(state, messages, force=True)
                await runtime._queue_continuous_followup(
                    state, chat_state, reply, reason="void_turn"
                )
                runtime._save_conversation(state, messages)
                continue

            turn_stream.finish(reply)

            # 回合结束再核一次：闸还锁着就强制说清楚（模型可能已答完，用户却以为还在跑）。
            terminal.emit_execution_gate_notice(state, messages, force=True)

            # P0-6：本轮跑中被缓存的插话，现在当新用户消息回灌队列（FIFO），
            # 下一轮 while 循环从 input_queue 取到、正常处理。
            while chat_state.deferred_inputs:
                chat_state.input_queue.put_nowait(chat_state.deferred_inputs.pop(0))

            await runtime._queue_continuous_followup(
                state, chat_state, reply, reason="turn_finished"
            )
            runtime._save_conversation(state, messages)

            dreaming_task = _maybe_start_dreaming(state, llm, chat_state)

    finally:
        if dreaming_task is not None and not dreaming_task.done():
            dreaming_task.cancel()

        # stdin 是 daemon thread，进程退出自动终止，不需要显式 cancel —— 但它
        # 阻塞在 readline 里会把 TTY 留在 raw 态，这里立刻复原（atexit 兜底再来一次）。
        terminal._restore_terminal_state(_saved_term)
        sys.stderr = _real_stderr  # 还原，别让包装流泄漏到 REPL 生命周期外
        await stop_mcp_servers(mcp_clients)
        runtime._save_conversation(state, messages)
        state.append_transcript("chat_session_end")
        print(f"对话已保存到 {runtime._orchestrator_state_path(state)}")

    return 0


async def _run_non_interactive_task(
    *,
    args,
    state,
    harness,
    llm,
    messages,
    chat_state,
    mcp_clients,
    saved_term,
) -> int:
    """Non-interactive single-run mode for --task-file (#1383 Items A & B).

    Exit codes:
      0 = complete / success
      1 = failed / error
      3 = blocked / needs_human_input
    """
    from core.pause_driver import NonInteractiveHumanInputRequired

    def _emit(payload: dict, code: int) -> int:
        if args.json_output:
            print(json.dumps(payload, ensure_ascii=False))
        elif payload.get("reply"):
            print(payload["reply"])
        elif payload.get("error"):
            print(payload["error"], file=sys.stderr)
        return code

    try:
        task_text = args.task_file.expanduser().read_text(encoding="utf-8").strip()
    except OSError as exc:
        await stop_mcp_servers(mcp_clients)
        terminal._restore_terminal_state(saved_term)
        return _emit({"status": "failed", "error": f"Cannot read --task-file: {exc}"}, 1)
    if not task_text:
        await stop_mcp_servers(mcp_clients)
        terminal._restore_terminal_state(saved_term)
        return _emit({"status": "failed", "error": "--task-file is empty"}, 1)

    from core import continuous_research
    from core.llm import is_transient_provider_error

    chat_state.non_interactive = True
    state.hook_state["_non_interactive"] = True
    ongoing = args.continuous and continuous_research.enabled(state)
    state._active_research_task_file = ongoing
    chat_state.input_queue.put_nowait(task_text)
    last_reply = ""
    exit_code = 0
    final_status = "complete"
    extra: dict = {}

    try:
        while not chat_state.input_queue.empty():
            user_input = chat_state.input_queue.get_nowait()
            try:
                reply = await runtime._run_one_turn(
                    state, harness, messages, llm, user_input, chat_state
                )
            except NonInteractiveHumanInputRequired as exc:
                final_status = "needs_human_input"
                exit_code = 3
                extra = {
                    "reason": exc.reason,
                    "question": getattr(exc.pause_event, "question", ""),
                }
                break
            except Exception as exc:
                if (ongoing and runtime._continuous_running(state)
                        and is_transient_provider_error(exc)
                        and (state.execution.signal or {}).get("requested_by") in (None, "runtime_failure")):
                    state.append_transcript("research_task_retry", error=type(exc).__name__)
                    if await runtime._queue_continuous_followup(state, chat_state, "", reason="turn_error"):
                        continue
                final_status = "failed"
                exit_code = 1
                extra = {"error": f"{type(exc).__name__}: {exc}"}
                break

            driver_status = runtime._turn_disposition(state)
            last_reply = reply
            runtime._save_conversation(state, messages)

            if driver_status == "blocked" and state.hook_state.get("autonomy_mode") != "continuous_research":
                final_status = "blocked"
                exit_code = 3
                break
            if not args.continuous:
                from core.coordinator_turn import current
                receipt = current(state)
                result_status = receipt.get("status")
                if receipt.get("cause") == "turn_cap":
                    result_status = "incomplete"
                final_status = "complete" if result_status == "completed" else (result_status or "incomplete")
                exit_code = 0 if final_status == "complete" else 1
                break
            void = ongoing and state.hook_state.pop("_void_turn_final", None)
            queued = await runtime._queue_continuous_followup(
                state, chat_state, reply, reason="void_turn" if void else "turn_finished"
            )
            phase = state.hook_state.get("continuous_phase")
            if not queued and (phase == "complete" or driver_status == "complete"):
                final_status = "complete"
                exit_code = 0
                break
    finally:
        state._active_research_task_file = False
        terminal._restore_terminal_state(saved_term)
        await stop_mcp_servers(mcp_clients)
        runtime._save_conversation(state, messages)
        state.append_transcript("chat_session_end")

    return _emit(
        {
            "status": final_status,
            "run_id": state.run_id,
            "project_id": state.project_id,
            "state_dir": str(state.root),
            "reply": last_reply,
            **extra,
        },
        exit_code,
    )


async def _main() -> int:
    previous = runtime._terminal_output
    runtime._terminal_output = terminal
    try:
        return await _run_repl()
    finally:
        runtime._terminal_output = previous


def main() -> int:
    try:
        code = run_async(_main())
    except KeyboardInterrupt:
        terminal._print_end_banner("interrupted")
        return 130
    except Exception as exc:
        logging.exception("Terminal UI exited unexpectedly")
        terminal._print_end_banner("crashed", f"{type(exc).__name__}: {exc}")
        return 1
    if code == 0:
        terminal._print_end_banner("normal")
    return code
