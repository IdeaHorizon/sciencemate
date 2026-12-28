"""统一的可取消子进程入口 —— 模型命令进操作系统的唯一咽喉。

模型进程只允许通过 ``spawn_and_wait`` 进入某个隔离后端（``core.isolation``），
后端由 ``HARNESS_EXECUTOR`` 选择；这里不知道也不该知道后端是 Docker、seatbelt
还是 cgroup。等待与 the execution cancellation event 竞争，取消或超时走后端的 ``terminate``，
宿主侧进程组也会被回收。``writable_roots=None`` 只供参数完全由框架控制的内部命令。

「唯一」由 ``tests/test_model_commands_reach_the_os_through_one_throat.py`` 扫盘钉着：
运行时 import 面上任何 argv 非字面量的子进程调用都得登记在 ``framework_exemptions.yaml``。
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import math
import os
import shutil as _shutil
from datetime import datetime as _dt, timezone as _tz
from pathlib import Path as _Path
from collections.abc import Callable
from typing import Any
import sys

from shared.lib import process_control

log = logging.getLogger(__name__)

_DRAIN_GRACE_S = 5.0
PROCESS_TREE_UNCONFIRMED = "HARNESS_PROCESS_TREE_UNCONFIRMED"


def process_tree_receipt(stderr: bytes | str) -> dict | None:
    """Decode cleanup diagnostics for a result already classified as unknown.

    The runtime transcript is the owner record. Payload stderr alone is never
    execution authority, and this helper cannot authorize a retry or a signal.
    """
    value = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else str(stderr)
    for line in reversed(value.splitlines()):
        if line.startswith(PROCESS_TREE_UNCONFIRMED + " "):
            try:
                receipt = json.loads(line[len(PROCESS_TREE_UNCONFIRMED) + 1:])
            except (TypeError, ValueError):
                continue
            if isinstance(receipt, dict):
                return receipt
    return None


def _tree_unknown(stderr: bytes, receipt: dict) -> tuple[str, None, bytes]:
    line = PROCESS_TREE_UNCONFIRMED + " " + json.dumps(receipt, ensure_ascii=False, separators=(",", ":"))
    return "unknown", None, stderr + (b"\n" if stderr and not stderr.endswith(b"\n") else b"") + line.encode() + b"\n"


def _observe_owned_scope(probe, *args, **kwargs):
    """Retry the original owner's OS inspection; never launch or replay its payload."""
    try:
        return probe(*args, **kwargs)
    except SystemError:
        # Some native process table reads race process exit on Darwin. A
        # successful return still requires the full original ownership checks.
        log.warning("Retrying process scope inspection after a native observer error", exc_info=True)
        return probe(*args, **kwargs)


async def _observe_tree(tree: process_control.ProcessTree) -> None:
    while True:
        sampling = asyncio.create_task(asyncio.to_thread(_observe_owned_scope, tree.sample))
        try:
            await asyncio.shield(sampling)
        except asyncio.CancelledError:
            # Do not race a still-running psutil sample against settlement.
            await sampling
            raise
        await asyncio.sleep(0.02)


async def _complete_owned(task):
    """Cancellation of a waiter cannot abandon an already accepted command."""
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    return task.result()


async def _settle_tree(state, proc, tree, observer, launch, kill_group, *,
                       backend_name, marker, payload_status, payload_returncode, owner_action_id=None) -> dict:
    """Close the existing synchronous owner before making its result terminal."""
    errors = []
    stop_argv = getattr(launch, "stop_argv", ()) if launch is not None else ()
    if payload_status in {"timeout", "cancelled"} and not stop_argv:
        # A full host census (including the in-flight sample below) can take
        # seconds under load. Stop the verified local group before waiting for
        # it, then still discover and settle every observed descendant.
        try:
            if _observe_owned_scope(tree.owns_group):
                kill_group()
        except Exception:
            log.warning("Early group stop failed, retrying during settlement", exc_info=True)
    if observer is not None:
        observer.cancel()
        observed = await asyncio.gather(observer, return_exceptions=True)
        for error in observed:
            if isinstance(error, Exception):
                errors.append(f"tree_observer_failed:{type(error).__name__}")
    try:
        await asyncio.to_thread(_observe_owned_scope, tree.discover)
    except Exception as exc:
        errors.append(f"tree_discovery_failed:{type(exc).__name__}")
    stopped = False
    if launch is not None and (stop_argv or payload_status in {"timeout", "cancelled"}):
        try:
            stopped = await asyncio.to_thread(launch.terminate)
            if stop_argv and stopped is False:
                errors.append("backend_scope_stop_unconfirmed")
        except Exception as exc:
            errors.append(f"backend_scope_stop_failed:{type(exc).__name__}")
    try:
        if _observe_owned_scope(tree.owns_group):
            kill_group()
    except Exception as exc:
        errors.append(f"group_cleanup_failed:{type(exc).__name__}")
    try:
        await asyncio.wait_for(proc.wait(), timeout=_DRAIN_GRACE_S)
    except (asyncio.TimeoutError, OSError) as exc:
        errors.append(f"root_exit_unconfirmed:{type(exc).__name__}")
    if payload_returncode is None:
        payload_returncode = proc.returncode
    try:
        report = await asyncio.to_thread(_observe_owned_scope, tree.settle, grace_s=1.0)
    except Exception as exc:
        errors.append(f"tree_settlement_failed:{type(exc).__name__}")
        report = {
            "cleanup_confirmed": False,
            "root": {"pid": tree.root_pid, "birth_identity": tree.identities[tree.root_pid]},
            "known_processes": [{"pid": pid, "birth_identity": identity}
                                for pid, identity in sorted(tree.identities.items())],
            "remaining_pids": [], "unknown_pids": sorted(tree.identities),
            "errors": [], "reaped_pids": [],
        }
    report["errors"].extend(errors)
    report["cleanup_confirmed"] = report["cleanup_confirmed"] and not errors
    from core import approvals

    operation = approvals.current_operation(state) or {}
    scope_kind = ("job" if backend_name == "win32" else "cgroup"
                  if getattr(launch, "unit", None) and stop_argv else "observed_tree")
    report.update({
        "owner": {"run_id": getattr(state, "run_id", None), "tool": operation.get("tool"),
                  "tool_call_id": operation.get("tool_call_id"),
                  "dispatch_anchor": operation.get("dispatch_anchor"),
                  "arguments_sha256": approvals.invocation_arguments_digest(operation.get("arguments"))},
        "payload_status": payload_status, "payload_returncode": payload_returncode,
        "basis": "kernel_scope" if scope_kind in {"job", "cgroup"} else "observed_tree",
        "scope": {"backend": backend_name, "kind": scope_kind,
                  "unit": getattr(launch, "unit", None), "launch_marker": marker},
        "safe_to_retry": False,
    })
    if owner_action_id is not None:
        report["owner"]["action_id"] = owner_action_id
    if scope_kind == "cgroup":
        report["scope"]["stop_confirmed"] = stopped is True
    if not report["cleanup_confirmed"] and scope_kind in {"observed_tree", "cgroup"}:
        try:
            report["scope"]["host"] = process_control.local_process_host()
            if await asyncio.to_thread(process_control.observe_previous_exit, report):
                report.update(cleanup_confirmed=True, remaining_pids=[], unknown_pids=[],
                              prior_observation_errors=list(report["errors"]), errors=[],
                              observation_source="process_tree_reobserved")
        except Exception as exc:
            log.warning("Could not reobserve the original process scope: %s", exc)
    if scope_kind == "observed_tree":
        report["observation_limits"] = [
            "A fast detached descendant that clears its marker before observation is not kernel-contained."
        ]
    if report["cleanup_confirmed"] and launch is not None:
        try:
            cleaned = await asyncio.to_thread(launch.cleanup)
            if cleaned is False:
                report["cleanup_confirmed"] = False
                report["errors"].append("backend_cleanup_unconfirmed")
        except Exception as exc:
            report["cleanup_confirmed"] = False
            report["errors"].append(f"backend_cleanup_failed:{type(exc).__name__}")
    if not report["cleanup_confirmed"] and getattr(launch, "scratch_dir", None) is not None:
        report["retained_scratch_path"] = str(launch.scratch_dir)
    if state is not None:  # Host capability probes have no run transcript.
        try:
            state.append_transcript("process_tree_settlement", **report)
            reaped = [pid for pid in report["reaped_pids"] if pid != proc.pid]
            if reaped:
                state.append_transcript("orphans_reaped", count=len(reaped), pids=reaped[:20])
        except Exception as exc:
            log.warning("process tree settlement record failed: %s", exc)
    # The transcript owns the full process list. Keep the model-facing receipt
    # bounded even if a Pool created thousands of children.
    receipt = dict(report)
    for key in ("known_processes", "remaining_pids", "unknown_pids", "errors", "reaped_pids"):
        receipt[key + "_count"] = len(report[key])
        receipt[key] = report[key][:32]
    transcript_path = getattr(state, "transcript_path", None)
    if transcript_path is not None:
        receipt["transcript_path"] = str(transcript_path)
        receipt["transcript_event"] = "process_tree_settlement"
    if not receipt["cleanup_confirmed"]:
        approvals.record_physical_unknown(state, receipt)
    return receipt


def group_killer(proc: asyncio.subprocess.Process) -> Callable[[], None]:
    """构造"杀掉整个进程组"的 kill_fn。

    必须配 `start_new_session=True` 使用（`test_builtin_bash_uses_group_kill`
    机械地钉着这一条）。那意味着子进程 `setsid()` 成了会话兼进程组组长，于是
    **它的 pgid 恒等于它的 pid** —— POSIX 保证，不需要问操作系统。

    这里原来是 `os.getpgid(proc.pid)`，取不到就退化成只杀直接子进程。两个问题：

      1. **有 race**：`bash -c "A && B &"` 的直接 bash 转眼就退出，asyncio 的
         watcher 线程随即回收它 —— spawn 与这一句之间只要被调度器插一下，
         getpgid 就抛。实测：16 路并发下必现（`tests/test_subprocess_kill.py`
         同款写法 16 次里红 3 次）。
      2. **退化路径正是它要修的那个 bug**：取不到 pgid 意味着直接子进程已经
         没了，此时 `proc.kill()` 什么都杀不到，真正攥着管道的后代活得好好的
         —— 那就是缺陷 A（E2E-5 那次 15.5 小时不返回）原封不动地回来了。

    别问一个答案会消失的问题。pid 是我们自己拿在手上的，不会消失。

    机制在 ``shared.lib.process_control.Group``（POSIX 进程组 / Windows Job）；这里只是
    把「整组」绑到这个 proc 上。
    """
    group = process_control.Group.of(proc.pid)

    def _kill() -> None:
        if group.kill():
            return          # 整组死了，或整组本来就没了 = 目的已达成
        # 因权限之类的真错误失败时，杀直接子进程聊胜于无。
        try:
            proc.kill()
        except (ProcessLookupError, OSError):
            pass

    return _kill


# 输出落文件并等直接进程退出，绝不拿管道 EOF 当完成判据。
_TAIL_READ_CAP = 256 * 1024
"""从输出文件尾部最多读多少 —— 跑几小时的作业日志可能上 GB，别全读进内存。"""


def _read_tail(path: str, cap: int = _TAIL_READ_CAP) -> bytes:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - cap))
            return f.read()
    except OSError:
        return b""


def _preserve_large_output(path: str, dest_dir: Any, label: str) -> str | None:
    """输出超过尾部读取上限时，把**完整**输出文件保留下来并返回新路径。

    完整输出本来就已经写在临时文件里了 —— 旧行为是只读尾部 256KB 然后把文件
    删掉，于是开头那段（求解器的参数校验错误、网格读取失败往往就在那里）被
    永久丢弃，模型只能反复重跑去猜。这里改成：大输出不删，挪到 run 目录下。
    """
    try:
        if os.path.getsize(path) <= _TAIL_READ_CAP:
            return None
        d = _Path(dest_dir) / ".harness" / "tool_output"
        d.mkdir(parents=True, exist_ok=True)
        stamp = _dt.now(_tz.utc).strftime("%Y%m%dT%H%M%S%f")
        dest = d / f"{label}-{stamp}.txt"
        _shutil.move(path, dest)
        return str(dest)
    except Exception:
        return None



def the_interpreter_for_model_code() -> str:
    """交给模型代码跑的那个 Python —— **这个问题只在这里回答一次**。

    答案永远是"跑着 harness 的这一个"（`sys.executable`）：模型写的科学代码要
    用的 numpy / matplotlib / ase，与 harness 自己用的是同一套依赖，装在同一份
    运行时里。源码 checkout、wheel 安装、`.app` 里随包分发 —— 三种形态下这句话
    都成立，而任何**绝对路径**都只在其中一种下成立。

    ## 为什么不是 `/usr/bin/python3`（2026-09-06 真机实测）

    Docker 年代它是对的：容器镜像里的 `/usr/bin/python3` 就是那份装好科学栈的
    解释器。删掉 Docker、改成原生执行之后，macOS 上它是 **Xcode 的 python
    3.9，没有 numpy** —— 实测现场是模型接连跑四条命令满硬盘找 numpy：

        ls -l /usr/bin/python3 /opt/homebrew/bin/python3; which python3
        find /usr/local/lib /opt/homebrew/lib /Library/Frameworks -name numpy -type d
        === any venv in project ===

    沙箱本身没问题（四条命令全 returncode 0）。缺的只是"用哪个 Python"这个
    答案，而它一直就在进程自己身上。
    """
    return sys.executable


async def spawn_and_wait(
    *args: str,
    state: Any,
    timeout: float,
    cwd: str | None = None,
    shell: bool = False,
    writable_roots: "list[Any] | None" = None,
    readonly_roots: "list[Any] | None" = None,
    spill_dir: Any = None,
    spill: "dict | None" = None,
    sandbox_limits: Any = None,
    network_access: bool = False,
    sandbox_environment: "dict[str, str] | None" = None,
    sandbox_home: str = "host",
    sandbox_ephemeral: bool = False,
    sandbox_private_cache: bool = False,
    sandbox_staged_workspace: bool = False,
    sandbox_restricted_reads: bool = False,
    sandbox_read_grants: "list[Any] | None" = None,
    owner_action_id: str | None = None,
) -> tuple[str, int | None, bytes, bytes]:
    """起子进程并等它**退出**。返回 (status, returncode, stdout, stderr)。

    status ∈ {"done", "cancelled", "timeout", "spawn_failed", "unknown"}。
    支持 Execution 中断信号抢占；这里等进程退出，不等管道 EOF。

    ``spawn_failed`` = **载荷一次都没跑**，returncode 恒为 None。三个来源：后端拒绝派发
    （契约错）、操作系统起不了最外层包装、以及**墙的最内层（我们自己的启动器）exec 载荷
    失败** —— 后者以普通非零码退出，只在 stderr 留一行约定标记
    （``core.isolation.launcher_refusal``）；不读那一行，"latexmk 不在 PATH"和"latexmk
    跑完返回 1"在这里长得一模一样，下游只能把前者当稿子的错（2026-09-15 node20 复现）。

    `writable_roots` 非 None = 这是模型控制的子进程。它只能通过
    ``core.isolation.select_backend()`` 交出的后端进入操作系统；后端不可用或
    契约无效时直接 ``spawn_failed``，这里没有绕开后端的路。None 只供参数完全
    由框架控制的内部进程。``sandbox_home`` 是 ``CommandSpec.home``：``host``（默认，用户的
    程序看见用户的家）或 ``own``（平台自带的程序住墙给的家）。``sandbox_ephemeral`` 是
    ``CommandSpec.ephemeral``：写下的东西一样都留不下（此时 ``writable_roots`` 为空、``cwd``
    必须给）—— 调度器的只读探查 shell（#1187，``core.sandbox.model_tool_wall``）。
    """
    import tempfile
    from core import approvals

    unsettled = approvals.current_physical_unknown(state)
    if unsettled is not None:
        status, returncode, stderr = _tree_unknown(b"", unsettled)
        return status, returncode, b"", stderr

    sandbox_launch = None
    windows_native = False
    backend_name = None
    if writable_roots is not None:
        from core import isolation as _isolation
        from core import sandbox as _sandbox

        from shared.lib.shell import posix_shell_argv

        inner = posix_shell_argv(args[0]) if shell else list(args)
        if not inner:
            return "spawn_failed", None, b"", b"empty sandbox command"
        sandbox_cwd = cwd
        if sandbox_cwd is None:
            if not writable_roots:
                return "spawn_failed", None, b"", b"a command with no writable root needs a cwd"
            first = _Path(writable_roots[0]).expanduser().resolve(strict=True)
            sandbox_cwd = str(first if first.is_dir() else first.parent)
        limits = sandbox_limits or _sandbox.SandboxLimits()
        limits = dataclasses.replace(limits, walltime_seconds=max(1, math.ceil(timeout)))
        # Synchronous commands have no device request. Only a managed GPU
        # job can consume the run's GPU approval.
        try:
            private_cache = _sandbox.check_command_grants(state, writable_roots, network_access=network_access)
            backend = _isolation.select_backend()
            backend_name = getattr(backend, "name", None)
            windows_native = getattr(backend, "name", "") == "win32"
            from core.review_dialogue import withheld_files
            spec = _isolation.CommandSpec(
                argv=tuple(inner),
                cwd=str(sandbox_cwd),
                writable_roots=tuple(_Path(p) for p in writable_roots),
                readonly_roots=tuple(_Path(p) for p in (readonly_roots or ())),
                limits=limits,
                environment=sandbox_environment,
                home=sandbox_home,
                # Only framework-built acquisition commands request this grant.
                network_access=bool(network_access),
                ephemeral=bool(sandbox_ephemeral),
                withheld_files=tuple(sorted(withheld_files(state))) if sandbox_ephemeral else (),
                private_cache=private_cache or sandbox_private_cache or sandbox_staged_workspace,
                staged_workspace=sandbox_staged_workspace,
                restricted_reads=sandbox_restricted_reads,
                read_grants=tuple(_Path(p) for p in (sandbox_read_grants or ())),
            )
            # 这条 run 跑在什么墙后面 —— 第一条命令之前记一次，进 transcript。
            # 记账层永不杀轮：记不上吵一声，命令照起（墙在 prepare 里，不在账本里）。
            try:
                _isolation.record_enforcement_once(state, backend)
            except Exception as exc:
                log.warning("isolation enforcement record failed: %s", exc)
            sandbox_launch = backend.prepare(spec, state=state)
            # Report remaining per-command limitations, e.g. creating files
            # directly inside a parent containing a protected subtree.
            for invariant, why in tuple(getattr(sandbox_launch, "unmet", ()) or ()):
                try:
                    state.append_transcript("isolation_gap", invariant=invariant, reason=why)
                except Exception as exc:
                    log.warning("isolation gap record failed: %s", exc)
        except Exception as exc:
            log.error("isolation backend rejected launch: %s", exc)
            return "spawn_failed", None, b"", str(exc).encode("utf-8", errors="replace")
        # 后端说了算：argv 它给，cwd / env 它给就用它的（原生后端把 cwd 和脱敏后的
        # 环境放在 Launch 上；镜像后端把 cwd 装进容器请求里，这里就是 None）。
        args, shell = tuple(sandbox_launch.argv), False
        cwd = getattr(sandbox_launch, "cwd", None)
        spawn_env = getattr(sandbox_launch, "env", None)
        # 本次命令独有的环境标记（#1094）：后代 —— 哪怕 setsid 出去 —— 都继承它，调用结束
        # 时没有 cgroup 可停的机器按它收尾。env 为 None 时原本是继承本进程环境，这里显式拷一份再加。
        launch_marker = process_control.new_launch_marker()
        spawn_env = {**(spawn_env if spawn_env is not None else os.environ),
                     process_control.LAUNCH_MARKER: launch_marker}
    else:
        spawn_env = None
        launch_marker = None

    out_f = tempfile.NamedTemporaryFile(prefix="hf_out_", suffix=".log", delete=False)
    err_f = tempfile.NamedTemporaryFile(prefix="hf_err_", suffix=".log", delete=False)
    out_path, err_path = out_f.name, err_f.name
    proc = spawn_task = wait_task = kill_task = None
    tree = observer = settlement_task = None
    try:
        spawn = (asyncio.create_subprocess_shell(args[0], cwd=cwd, env=spawn_env,
                                                 stdout=out_f, stderr=err_f,
                                                 stdin=asyncio.subprocess.DEVNULL,
                                                 **process_control.group_spawn_kwargs())
                 if shell else
                 asyncio.create_subprocess_exec(*args, cwd=cwd, env=spawn_env,
                                                stdout=out_f, stderr=err_f,
                                                stdin=asyncio.subprocess.DEVNULL,
                                                **process_control.group_spawn_kwargs()))
        try:
            spawn_task = asyncio.ensure_future(spawn)
            proc = await asyncio.shield(spawn_task)
        except Exception as e:
            return "spawn_failed", None, b"", str(e).encode()

        kill = group_killer(proc)
        if sandbox_launch is not None:
            tree = process_control.ProcessTree(proc.pid, marker=launch_marker)
            observer = asyncio.create_task(_observe_tree(tree))
        wait_task = asyncio.ensure_future(proc.wait())
        from core.cancellation import execution_for
        interruption = execution_for(state).event
        kill_task = asyncio.create_task(interruption.wait())
        done, _ = await asyncio.wait([wait_task, kill_task], timeout=timeout,
                                     return_when=asyncio.FIRST_COMPLETED)
        if kill_task in done:
            # The Execution owns loop transfer. A broken control primitive is
            # an execution failure; never silently leave a payload unstoppable.
            kill_task.result()
        if wait_task in done:
            status = "done"
        else:
            status = "cancelled" if (kill_task is not None
                                     and kill_task in done) else "timeout"
            if sandbox_launch is None:
                kill()
                try:
                    await asyncio.wait_for(asyncio.shield(wait_task), timeout=_DRAIN_GRACE_S)
                except Exception:
                    kill()
        if kill_task is not None and not kill_task.done():
            kill_task.cancel()
        # Windows cannot rename a file while our capture handles still own it.
        # The process has settled; close them before preserving complete output.
        out_f.close()
        err_f.close()
        _out_b, _err_b = _read_tail(out_path), _read_tail(err_path)
        returncode = proc.returncode
        payload_returncode = returncode
        if status == "done" and sandbox_launch is not None:
            # 墙的最内层是我们自己的启动器（landlock / _exec.py / win32）：它 exec 载荷
            # 失败时以普通非零码退出、并在 stderr 打一行约定标记。那次载荷一次都没跑，
            # 退出码是启动器的、不是命令的 —— 按 spawn_failed 交出去，下游才分得开
            # 「缺工具链」和「命令自己失败」。
            from core import isolation as _isolation

            if _isolation.launcher_refusal(_err_b) is not None:
                status, returncode = "spawn_failed", None
            else:
                # 撞了资源墙就说是哪堵（#1179）。cgroup 把 OOM 杀掉的命令在这里本来只剩一个
                # 裸 rc=-9 —— 和「被 SIGKILL」「被取消」一模一样，模型只能猜。墙记在哪只有
                # 后端知道（linux：这条命令那片 cgroup 的 memory.events），这里只负责翻成
                # HARNESS_SANDBOX_LIMIT 词表：stderr 末尾补一行标记、退出码换成词表的码，
                # run_bash / execute_python / safe_bash 据此报 sandbox_resource_exhausted。
                # 必须在 finally 的 cleanup 之前问 —— cleanup 会把记着这件事的 cgroup 收走。
                # 记账层，永不杀轮：问不出来就照旧交原始退出码。
                hit = None
                witness = getattr(sandbox_launch, "limit_hit", None)
                if callable(witness):
                    try:
                        hit = await asyncio.to_thread(witness, returncode)
                    except Exception as exc:
                        log.warning("isolation limit witness failed: %s", exc)
                if hit is not None:
                    resource, detail = hit
                    line = (f"{_isolation.SANDBOX_LIMIT_MARKER} {resource} {detail} "
                            f"returncode={returncode}\n")
                    if _err_b and not _err_b.endswith(b"\n"):
                        line = "\n" + line          # 标记独占一行，别粘在载荷最后半行上
                    # 写进文件而不只是拼到尾巴上：大输出落盘保留时，完整 stderr 里也得有这一行。
                    with open(err_path, "ab") as _ef:
                        _ef.write(line.encode("utf-8"))
                    _err_b = _read_tail(err_path)
                    returncode = _isolation.SANDBOX_LIMIT_EXIT_CODES[resource]
        if tree is not None:
            settlement_task = asyncio.create_task(_settle_tree(
                state, proc, tree, observer, sandbox_launch, kill,
                backend_name=backend_name, marker=launch_marker, owner_action_id=owner_action_id,
                payload_status=status, payload_returncode=payload_returncode))
            receipt = await asyncio.shield(settlement_task)
            _out_b, _err_b = _read_tail(out_path), _read_tail(err_path)
            if not receipt["cleanup_confirmed"]:
                before_receipt = len(_err_b)
                status, returncode, _err_b = _tree_unknown(_err_b, receipt)
                # Retained full stderr must include the actual cleanup receipt.
                with open(err_path, "ab") as _ef:
                    _ef.write(_err_b[before_receipt:])
            elif status in {"timeout", "cancelled"}:
                returncode = proc.returncode
        if spill is not None and spill_dir is not None:
            _op = _preserve_large_output(out_path, spill_dir, "stdout")
            _ep = _preserve_large_output(err_path, spill_dir, "stderr")
            if _op:
                spill["stdout_path"] = _op
            if _ep:
                spill["stderr_path"] = _ep
        if windows_native:
            # Windows 原生程序按 OEM 代码页（中文机 CP936）或 UTF-16LE（wsl.exe）写字节，
            # 下游每个调用方都按 UTF-8 解（#1263 诊断包：模型拿 od / iconv 一条条试编码）。
            # 编码是起进程之前就确定的事实，在这里转一次。只转交出去的尾巴，落盘的完整输出不动。
            from shared.lib.native_output import to_utf8

            _out_b, _err_b = to_utf8(_out_b), to_utf8(_err_b)
        return status, returncode, _out_b, _err_b
    except asyncio.CancelledError:
        # Task.cancel() bypasses the interruption/timeout branch above. Settle the
        # same owned launch before propagating cancellation to its caller.
        if proc is None and spawn_task is not None:
            try:
                proc = await _complete_owned(spawn_task)
            except Exception as exc:
                log.warning("cancelled process creation failed: %s", exc)
        if proc is not None:
            if sandbox_launch is not None:
                if tree is None:
                    tree = process_control.ProcessTree(proc.pid, marker=launch_marker)
                if settlement_task is None:
                    settlement_task = asyncio.create_task(_settle_tree(
                        state, proc, tree, observer, sandbox_launch, group_killer(proc),
                        backend_name=backend_name, marker=launch_marker, owner_action_id=owner_action_id,
                        payload_status="cancelled", payload_returncode=proc.returncode))
                # Cancellation may be repeated while shutdown is in progress.
                # The same owner still completes its bounded settlement once.
                await _complete_owned(settlement_task)
            else:
                group_killer(proc)()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=_DRAIN_GRACE_S)
                except Exception:
                    group_killer(proc)()
        raise
    finally:
        if sandbox_launch is not None and proc is not None and settlement_task is None:
            # A capture/diagnostic exception also cannot abandon an accepted
            # payload. This is the same owner, not another execution attempt.
            tree = tree or process_control.ProcessTree(proc.pid, marker=launch_marker)
            settlement_task = asyncio.create_task(_settle_tree(
                state, proc, tree, observer, sandbox_launch, group_killer(proc),
                backend_name=backend_name, marker=launch_marker, owner_action_id=owner_action_id,
                payload_status="unknown", payload_returncode=proc.returncode))
            await _complete_owned(settlement_task)
        if sandbox_launch is None and proc is not None and proc.returncode is None:
            group_killer(proc)()
            try:
                await asyncio.wait_for(proc.wait(), timeout=_DRAIN_GRACE_S)
            except Exception:
                group_killer(proc)()
        for pending in (kill_task, wait_task):
            if pending is not None and not pending.done():
                pending.cancel()
        await asyncio.gather(*(task for task in (kill_task, wait_task) if task is not None),
                             return_exceptions=True)
        if sandbox_launch is not None and proc is None:
            # The outer spawn was refused, so no accepted payload owns scratch.
            sandbox_launch.cleanup()
        for f, p in ((out_f, out_path), (err_f, err_path)):
            try:
                f.close()
            except Exception:
                pass
            try:
                os.unlink(p)
            except OSError:
                pass
