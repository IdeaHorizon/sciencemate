"""Observed timeout history and practical recovery guidance.

Counts, coarse target signatures and partial logs describe previous attempts.
They never decide execution admission or require a tool switch. The physical
executor owns termination and cleanup; an unconfirmed process tree remains
with its original owner and must not be blindly resubmitted.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from .bash_semantics import BashAnalysis, analyze_bash, analyzer_unavailable_reason

# 超时账本存放位置（state.hook_state 跨 pause/resume 保持，正合适）
_LEDGER_KEY = "_timeout_ledger"

# 残留输出保留长度：够看清进度条和最后的报错，又不至于灌爆上下文
_PARTIAL_TAIL = 2000

_URL_RE = re.compile(r"https?://[^\s'\"|;)&]+")

_SCHEDULER_SUBMITTERS = frozenset({"sbatch", "qsub", "bsub", "salloc"})
_SCHEDULER_QUERY_OPTIONS = frozenset({"--help", "--usage", "--version", "-h", "-v"})


def _query_only(args: tuple[str, ...]) -> bool:
    return bool(args) and all(arg.lower() in _SCHEDULER_QUERY_OPTIONS for arg in args)


def bash_analyzer_unavailable_reason() -> str | None:
    return analyzer_unavailable_reason()


@dataclass(frozen=True)
class BashExecutionDecision:
    analysis: BashAnalysis
    known_background_launch: bool
    known_srun_launch: bool
    uncertainty_kind: str | None

    @property
    def unverifiable_execution(self) -> bool:
        return self.uncertainty_kind is not None


def classify_bash_execution(cmd: str) -> BashExecutionDecision:
    analysis = analyze_bash(cmd)
    known_background = (
        analysis.backgrounded
        or analysis.detached_launch
        or any(
            invocation.head in _SCHEDULER_SUBMITTERS
            and not _query_only(invocation.args)
            for invocation in analysis.scheduler_invocations
        )
    )
    known_srun = any(
        invocation.head == "srun" and not _query_only(invocation.args)
        for invocation in analysis.scheduler_invocations
    )
    if analysis.analyzer_unavailable is not None:
        uncertainty = "analyzer_unavailable"
    elif analysis.ignore_errors_build:
        uncertainty = "ignore_errors_build"
    elif analysis.parse_error:
        uncertainty = "parse_error"
    elif analysis.dynamic_execution:
        uncertainty = "dynamic_execution"
    else:
        uncertainty = None
    return BashExecutionDecision(
        analysis=analysis,
        known_background_launch=known_background,
        known_srun_launch=known_srun,
        uncertainty_kind=uncertainty,
    )


def looks_backgrounded(cmd: str) -> bool:
    """Whether the analyzer proved an unmanaged background launch."""
    return classify_bash_execution(cmd).known_background_launch


# 判决拆除·第三波（te:195/247 删，2026-09-02）：
#   - `uses_srun` + safe_bash 裸 srun 墙：Attempt 沙盒 network=none，srun 连不上
#     slurmctld，现实自己拒绝，纯预测墙；唯一调用点随删。
#   - `managed_submission_requirement`：「声明 expected_duration_s≥600 就必须走
#     submit_job」是路线仪式（check_after 分支早已死：注册表先 pop 掉该参数）。
#     长命令照跑，受 timeout 与沙盒 walltime 约束；safe_bash 在结果与 transcript
#     上见证 `managed_submission_recommended`（阈值仍由这里唯一声明）。
_SYNC_LONG_THRESHOLD_S = 600


def target_signature(cmd: str) -> str:
    """给命令算一个"目标"签名，用来跨不同写法归并同一件事。

    带 URL 的命令按 **远端 host** 归并：``git clone https://github.com/...``、
    ``curl -L https://github.com/...``、``wget https://github.com/...`` 是同一件
    事的三种写法，按整条命令文本做签名会把它们算成三次"第一次超时"，升级阶梯
    永远升不上去 —— 这正是实证里发生的事。不带 URL 的命令退回归一化文本。
    """
    m = _URL_RE.search(cmd or "")
    if m:
        netloc = urlparse(m.group(0)).netloc
        if netloc:
            return f"host:{netloc}"
    return "cmd:" + " ".join((cmd or "").split())[:200]


def _ledger(state: Any) -> dict:
    store = getattr(state, "hook_state", None)
    if store is None:            # 极端情况下（裸 state）退化成不记账，但不报错
        return {"total": 0, "by_target": {}}
    led = store.get(_LEDGER_KEY)
    if not isinstance(led, dict):
        led = {"total": 0, "by_target": {}}
        store[_LEDGER_KEY] = led
    led.setdefault("total", 0)
    led.setdefault("by_target", {})
    return led


def timeout_count(state: Any, cmd: str) -> int:
    """这个目标此前已经同步超时过几次（不含本次）。"""
    return int(_ledger(state)["by_target"].get(target_signature(cmd), 0))


def record_timeout(state: Any, cmd: str) -> int:
    """记一次超时，返回该目标累计超时次数（含本次）。"""
    led = _ledger(state)
    sig = target_signature(cmd)
    n = int(led["by_target"].get(sig, 0)) + 1
    led["by_target"][sig] = n
    led["total"] = int(led.get("total", 0)) + 1
    return n



def _timeout_guidance(level: int, timeout_s: int, has_partial: bool) -> str:
    """Offer choices based on actual progress, without an admission counter."""
    progress = ("先查看 partial_stdout/partial_stderr 和已有文件，保留可复用的进展。"
                if has_partial else "本次没有可用残留输出；先检查已有文件和实际瓶颈。")
    return (
        f"本次执行在 {timeout_s} 秒后超时；同一粗粒度目标累计超时 {level} 次，次数仅作观察。"
        f"{progress}\n"
        "确认前次进程已收敛、任务仍有界且不会重复不可逆副作用后，可以按任务继续同步执行，"
        "合理调整 timeout、续传或复用增量构建结果；不要自动删除半成品重来。\n"
        "需要跨调用存活、调度或持续恢复的工作可使用 submit_job，由其真实 owner 跟踪。"
        "缺少会改变任务决策的信息时再询问用户，无需为超时次数补批准。\n"
        "如果清理结果是 unknown，应由原 owner 对账；不要把未知执行当作已失败后盲目重提。"
    )


def build_timeout_payload(
    state: Any,
    *,
    tool: str,
    cmd: str,
    timeout_s: int,
    stdout: bytes | str = b"",
    stderr: bytes | str = b"",
) -> dict:
    """把裸 timeout 换成"带残留输出 + 带出路 + 带次数"的结构化返回值。

    调用点在停止沙盒之后调用；``stdout``/``stderr`` 是执行器收回的残留输出。
    """
    def _tail(b: bytes | str) -> str:
        s = b.decode("utf-8", errors="replace") if isinstance(b, bytes) else (b or "")
        return s[-_PARTIAL_TAIL:]

    out_tail, err_tail = _tail(stdout), _tail(stderr)
    has_partial = bool(out_tail.strip() or err_tail.strip())
    level = record_timeout(state, cmd)

    payload = {
        "status": "timeout",
        "cmd": cmd[:200],
        "timeout_s": timeout_s,
        "timeout_count_for_target": level,
        "target": target_signature(cmd),
        "made_output_before_kill": has_partial,
        "partial_stdout": out_tail,
        "partial_stderr": err_tail,
        "next_steps": _timeout_guidance(level, timeout_s, has_partial),
    }
    try:
        state.append_transcript(
            "bash_timeout", tool=tool, cmd_preview=cmd[:200],
            timeout_s=timeout_s, target=target_signature(cmd),
            count=level, made_output=has_partial)
    except Exception:
        pass                      # 观测性失败不能影响命令返回
    return payload
