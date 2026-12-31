"""win32 后端：受限完整性级别（Low IL）令牌守写边界，Job Object 守资源与整组可杀。

Windows 上没有 seatbelt、没有 Landlock、没有 cgroup。守同一批不变量的**免管理员**原生
原语是（RFC #848 §11 真机验证过）：

* **Low IL 主令牌**：把载荷令牌降到 Low（降自己不需要管理员）。Low-IL 进程写不了默认
  （Medium）标签的对象。由启动器按最终目录规则核实每个对象，仅修正不符的 Low / Medium 标签。
  每个已有对象独立核验。目录通知不保证覆盖通过外部硬链接发生的权限变化。
* **可写根下的 ``.git`` 打 Medium 标签**：Medium ≥ Low，Low-IL 写不进；给对象打不高于
  自己令牌的标签不需要特权（打 High 才要 SeRelabelPrivilege=管理员，非管理员打 High 会
  静默失败 —— git_unwritable 一度探针为 false 就栽在这）。→ GIT_UNWRITABLE。
* **Job Object**：JOB_MEMORY / PROCESS_MEMORY（MEM_CAP）、ACTIVE_PROCESS（PIDS_CAP）、
  KILL_ON_JOB_CLOSE（启动器持 job 句柄，被杀即整树亡 —— GROUP_KILL 的第二重保险）。

墙钟与整组清扫由咽喉给（和 darwin / linux 一样）。**守不到**：NET_DENY —— Low-IL 仍能连
localhost / 外网。守不到就**记在账上**（``isolation_enforcement`` 事件），由自主档按
``HARNESS_ENFORCEMENT_POLICY`` 决定够不够进无人值守，不假装（[[feedback_absent_check_looks_like_passed_check]]）。

守不到的原因**不是**"Windows 没有免管理员的断网原语"—— RFC #848 记的这条前提已被
真机实测推翻（#931，2026-09-10，非管理员 Win11）：零能力的 AppContainer（不给
``internetClient``）免管理员、真断得掉网，随包原生 python / tectonic 在里面照常跑。
拦路的是**模型的 shell**：随包 MSYS2 bash 在 AppContainer 里起不来（``0xC0000142``
STATUS_DLL_INIT_FAILED —— cygwin 运行时要在全局命名对象空间建共享内存做 fork 模拟，
AppContainer 只有私有命名空间）。换 shell / 原生载荷与 MSYS 载荷分两档 / 接受现状，
三条路都还没拍板，见 #931；在那之前本后端不给 NET_DENY。

与 darwin / linux 不同：seatbelt / bwrap / landlock 是"把 argv[0] 换成沙箱工具再 exec"；
Windows 不能给自己降 IL 再 exec（要用**新令牌**起进程），所以走一个独立启动器
``_win32_exec.py``：咽喉起 ``python _win32_exec.py run '<spec>' -- cmd``，它施加隔离、
``CreateProcessAsUser`` 起载荷、等它退出、透传退出码。形状照抄 linux.py 的 Landlock 路径
（``python _landlock_exec.py '<roots>' -- cmd``）。

可写面是**纯放行**模型（和 Landlock 一样没有"放行父目录再拒子目录"的共享层）：不能去给
共享的系统 TEMP / 用户缓存打 Low 标签（会污染别的进程在那儿的新文件，且非管理员未必有权）。
所以只给命令自己的根 + 一个私有 scratch 打 Low，worktree 其余部分因为没打标签而天然（Medium）
拒写。

能力靠**行为探针**：``python _win32_exec.py probe`` 真降令牌、真打标签、真写一次、真装满一个
job，把实测结果按 JSON 报回来 —— 不是按功能名猜的承诺。探针在**子进程**里跑（照抄 linux
探 landlock 的做法），这样本模块在非 Windows 上 import 也不会去碰只有 Windows 才有的
``ctypes.wintypes``。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from shared.lib.process_control import background_spawn_kwargs
from pathlib import Path
from typing import Any

from . import CommandSpec, Invariant, IsolationContractError
from ._native import (
    NativeLaunch,
    payload_environment,
    private_scratch,
    write_layers,
)

_WIN32_EXEC = Path(__file__).with_name("_win32_exec.py")

# 探针 JSON 字段 → 不变量。这四条纯由 win32 机制供给，只能实测；walltime / group_kill
# 由咽喉另行保证（见模块 docstring），不在此表。
_PROBE_INVARIANTS = {
    "write_boundary": Invariant.WRITE_BOUNDARY,
    "git_unwritable": Invariant.GIT_UNWRITABLE,
    "readonly_carveout": Invariant.READONLY_CARVEOUT,
    "mem_cap": Invariant.MEM_CAP,
    "pids_cap": Invariant.PIDS_CAP,
}


def _probe() -> tuple[frozenset[Invariant], str, bool]:
    """(守到的不变量, 守不到的原因, 墙给的家接不接得住)。"""
    if sys.platform != "win32":
        return frozenset(), f"not win32: {sys.platform}", False
    if not _WIN32_EXEC.exists():
        return frozenset(), "win32 launcher missing", False
    try:
        out = subprocess.run(
            [sys.executable, "-I", "-B", str(_WIN32_EXEC), "probe"],
            capture_output=True, text=True, timeout=60, check=False,
            **background_spawn_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return frozenset(), f"win32 probe failed to run: {exc}", False
    try:
        reported = json.loads((out.stdout or "").strip() or "{}")
    except ValueError:
        detail = (out.stderr or "").strip()[:200]
        return frozenset(), f"win32 probe returned no JSON: {detail}", False
    # 咽喉给的两条（和 darwin / linux 一致）：墙钟 + 整组清扫。Windows 上整组清扫由
    # process_control 的 Job(KILL_ON_JOB_CLOSE) 保证，启动器自己的 job 是第二重。
    caps = {Invariant.WALLTIME, Invariant.GROUP_KILL}
    for field, invariant in _PROBE_INVARIANTS.items():
        if reported.get(field) is True:
            caps.add(invariant)
    if reported.get("readonly_file") is not True:
        caps.discard(Invariant.READONLY_CARVEOUT)
    home = reported.get("payload_home") is True
    if Invariant.WRITE_BOUNDARY not in caps:
        missing = [f for f in _PROBE_INVARIANTS if not reported.get(f)]
        return frozenset(), ("win32 write boundary not enforced here "
                             f"(probe missing: {', '.join(missing) or 'unknown'})"), home
    return frozenset(caps), "", home


class Win32Backend:
    name = "win32"
    restricted_read_reason = (
        "Native Windows cannot restrict file reads for this action. "
        "本机无法限定文件读取范围，命令未启动。请勿重试。需要具备读取隔离能力的执行目标，如配有 bubblewrap 的 WSL。"
    )

    def __init__(self) -> None:
        self._caps: frozenset[Invariant] | None = None
        self._reason = ""
        self._home = False

    def capabilities(self) -> frozenset[Invariant]:
        if self._caps is None:
            self._caps, self._reason, self._home = _probe()
        return self._caps

    @property
    def payload_home_scope(self) -> str:
        """墙给的家（``_native.payload_home``）在这台机器上兑现到哪一步。

        ``container``：换掉 ``USERPROFILE`` 之后系统接口给出的 LocalAppData 跟着进了墙给
        的家（探针真起载荷问过、写过）。``env_only``：只有看环境变量的程序进得了家，走
        Known Folder 的程序仍拿到真家、写不进去 —— 组策略把文件夹重定向成绝对路径的
        机器就是这样。缺口默认可见，不默认消失。
        """
        self.capabilities()
        return "container" if self._home else "env_only"

    @property
    def unix_socket_reachable(self) -> bool:
        """本后端不给 NET_DENY（记在账上；原因是 MSYS bash 进不了 AppContainer，不是
        Windows 没有断网原语，见模块 docstring 与 #931），AF_UNIX socket 同理够得到。
        缺口默认可见（#845 的同族）。"""
        return True

    @property
    def unavailable_reason(self) -> str:
        self.capabilities()
        return self._reason

    def prepare(self, spec: CommandSpec, *, state: Any) -> NativeLaunch:
        del state
        # MIC limits writes. It cannot hide a single review file either.
        if spec.restrict_reads or spec.withheld_files:
            raise IsolationContractError(self.restricted_read_reason)
        if sys.platform == "win32" and spec.readonly_roots:
            if Invariant.READONLY_CARVEOUT not in self.capabilities():
                raise IsolationContractError(
                    "Windows cannot verify read-only files and directories (readonly_carveout). "
                    "Run python -I core/isolation/_win32_exec.py probe before retrying."
                )
        scratch_dir = private_scratch()
        layers = write_layers(spec.writable_roots, spec.readonly_roots, scratch_dir=scratch_dir,
                              persistent_cache=spec.persistent_cache)
        limits = spec.limits
        # 可写面用 ``layers.writable``（声明的根 + 私有 scratch + harness 自己的缓存
        # 子目录）。共享 /tmp 与整棵用户缓存已经不在里面了 —— 收窄发生在 write_layers，
        # 每个后端同一份答案（#872）。
        #
        # 只读洞不必靠补集覆盖：Windows 的 deny 原语已经存在（重打 Medium 标签，git
        # 那条就是这么做的），所以这里把 carve-out 原样交给启动器按深度序打标签。
        carve_outs = sorted(layers.carve_outs(), key=lambda item: len(item.parts))
        # 载荷是 MSYS 程序（模型的 bash、本地作业脚本的 bash）时，原生进程起它要替它做两件
        # login shell 才做的事：它的 /usr/bin 上 PATH（#1203），命令行按 Cygwin 规则加引号
        # （#1204，启动器据 "msys" 照办）。判据只有一处：shared.lib.shell.msys_runtime_bin。
        from shared.lib.shell import msys_runtime_bin

        msys_bin = msys_runtime_bin(spec.argv[0]) if spec.argv else None
        payload_spec = {
            # All explicit read-only roots participate, including a directory
            # made writable by an earlier call. Deepest rule wins.
            "layers": [[str(path), mode] for path, mode in layers.ordered],
            "writable": [str(p) for p in layers.writable],
            "readonly": [str(p) for p in carve_outs],
            "readonly_files": [
                str(p) for p, mode in layers.ordered if mode == "ro" and p.is_file()
            ],
            "git": [str(p) for p in layers.git],
            "memory_bytes": int(getattr(limits, "memory_bytes", 0) or 0),
            "pids": int(getattr(limits, "pids", 0) or 0),
            "msys": msys_bin is not None,
            # 启动器自己进 cwd（#943）。不进的话，不传 cwd 的老调用方只能靠
            # core.sandbox._native_launch 拿 POSIX shell 包一层 `cd` —— 而 Windows 上那是
            # MSYS bash：原生 python 起它时 MSYS 运行时按 Cygwin 规则重新解析命令行
            # （引号里的 `\\` 折成 `\`），本行这份 JSON 里的每个 Windows 路径都被折坏，
            # 启动器 json.loads 失败、打 usage、退 64，载荷一行没跑。
            "cwd": spec.cwd,
            # 权限账本（RFC_WORKER_START_IS_NOT_A_GATE §3.9）：启动器每打一个标签记一行。平台经
            # HARNESS_PERMISSIONS_JOURNAL 告知；没说（CLI 用法）→ 不记。启动器的环境是裁过的，所以走 spec。
            "journal": os.environ.get("HARNESS_PERMISSIONS_JOURNAL") or "",
        }
        argv = [sys.executable, "-I", "-B", str(_WIN32_EXEC), "run", json.dumps(payload_spec),
                "--", *spec.argv]
        return NativeLaunch(
            argv=argv,
            cwd=spec.cwd,
            env=payload_environment(spec.environment, scratch_dir=scratch_dir, home=spec.home,
                                    msys_bin=msys_bin, persistent_cache=spec.persistent_cache),
            scratch_dir=scratch_dir,
            cwd_in_argv=True,
        )
