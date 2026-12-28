"""OS 启动的第一个 shell 可执行文件 —— 一处回答。

框架把模型命令包进一层 POSIX shell 再交给隔离后端启动（macOS 用系统 zsh 的 sh 兼容模式；
其他 POSIX 系统用 /bin/sh）
或 `/bin/bash -o pipefail -c <命令>`（模型命令，要 pipefail）。**Windows 上没有
`/bin/bash`**：模型的 shell 是随包 Git for Windows 的 MSYS2 `bash.exe` —— `bash_semantics`
那道语义闸、`env -i /bin/bash -o pipefail` 那份契约、模型沉淀的 run_bash 经验，全都据此
成立（RFC #848 §4.7）。

**只有 OS 启动的第一个 shell 可执行文件（某个 argv 的 argv[0]）要走这里。** 命令字符串
**里面**出现的 `/bin/bash`、`/usr/bin/env` 由那个 shell（在 Windows 上就是 MSYS bash）
自己解析，不用改。远端集群作业（k8s 模板里的 `/bin/bash`）跑在集群的 Linux 上，也不走这里。
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

__all__ = ["posix_shell", "posix_shell_argv", "bash_shell", "msys_runtime_bin",
           "prepare_source", "prepare_for_execution"]

_WINDOWS = sys.platform == "win32"


def bash_shell() -> str:
    """模型命令跑的那个 shell（bash，支持 `-o pipefail`）。POSIX：`/bin/bash`；
    Windows：随包 MSYS2 `bash.exe`。"""
    return _windows_bash() if _WINDOWS else "/bin/bash"


def posix_shell() -> str:
    """POSIX shell；显式 Bash 调用仍由 :func:`bash_shell` 选择。

    macOS 的 /bin/sh 可选择 Apple Bash 3.2，其 heredoc 忽略 TMPDIR、直接写共享
    /tmp。系统 zsh 的 sh 模式使用私有 TMPPREFIX，且保留 pipefail 等既有行为。
    启动时须使用 posix_shell_argv 带上兼容选项。不回退或安装软件；缺失照实报失败。
    """
    if _WINDOWS:
        return _windows_bash()
    return "/bin/zsh" if sys.platform == "darwin" else "/bin/sh"


def posix_shell_argv(command: str, *arguments: str) -> list[str]:
    """shell 与选项分开传 argv；不把含空格的启动选项伪装成 executable。"""
    options = ["--emulate", "sh", "-f"] if not _WINDOWS and sys.platform == "darwin" else []
    return [posix_shell(), *options, "-c", command, *arguments]


def _windows_bash() -> str:  # pragma: no cover - 由 Windows 真机与 tests 的注入覆盖
    """随包 Git for Windows 的 MSYS2 bash。

    次序：显式 `HARNESS_BASH` 覆盖 → 随包布局 `<python 前缀>/../git/usr/bin/bash.exe`
    （打包 P2）→ 从 PATH 上的 `git.exe` 反推它自带的 MSYS bash → Git for Windows 标准
    安装位置。

    **绝不回落到 `shutil.which("bash")`**：装了 WSL 的机器上，PATH 上第一个 `bash.exe`
    是 WindowsApps 里的 **WSL 启动器**，它会把模型命令整个丢进 WSL2 的 Ubuntu（`uname -o`
    变 GNU/Linux）—— 而 RFC #848 明确拒绝 WSL 路线，模型必须跑在受我们沙箱控制的原生
    MSYS bash 里。真机实测（desktop-9el2944）坐实：`which("bash")` 命中的正是 WSL。
    找不到受管 MSYS Bash 就显式失败，绝不让 Windows PATH 接管并转入 WSL。
    """
    override = os.environ.get("HARNESS_BASH", "").strip()
    if override:
        return override

    candidates: list[Path] = [Path(sys.prefix).parent / "git" / "usr" / "bin" / "bash.exe"]
    git = shutil.which("git")
    if git:
        # Git for Windows：<git>/cmd/git.exe 或 <git>/bin/git.exe → <git>/usr/bin/bash.exe
        git_root = Path(git).resolve().parent.parent
        candidates.append(git_root / "usr" / "bin" / "bash.exe")
    for base in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"),
                 os.environ.get("LOCALAPPDATA")):
        if base:
            candidates.append(Path(base) / "Git" / "usr" / "bin" / "bash.exe")
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    raise FileNotFoundError("Git for Windows Bash is unavailable; repair the installation or set HARNESS_BASH")


def msys_runtime_bin(program: str) -> str | None:
    r"""``program`` 是 MSYS 程序就返回它所在的目录（MSYS 的 ``/usr/bin``），否则 None。POSIX 恒 None。

    判据是**机械的**：和 ``msys-2.0.dll`` 同目录 —— Windows 加载器先在程序自己的目录找 DLL，
    所以这个目录里的程序（Git for Windows 的 ``usr/bin/bash.exe``、``sh.exe``……）跑的都是
    这一份 MSYS 运行时。不按名字猜：随包布局、系统 Git、``HARNESS_BASH`` 指过去的 MSYS2
    都一样认；WSL 的 ``bash.exe``（System32 / WindowsApps）旁边没有它，不认。

    原生进程起 MSYS 程序要替它做两件 login shell 才会做、我们直接起 ``bash.exe`` 就没人做
    的事（调用方：``core.isolation.win32``）：

    * 它自己的 ``/usr/bin`` 放上 PATH（#1203）。``mkdir``、``cut``、``find``、``sort`` 都在
      那里；Git for Windows 只把 ``cmd``/``bin`` 放上全局 PATH，于是本地作业脚本
      ``mkdir: command not found`` 退 127。只给这个子进程放、不放全局：放全局最前面，后端里
      按 PATH 找 ``find``/``sort`` 的都拿到 MSYS 版；放全局最后面，bash 里的 ``find`` 先撞上
      System32 的 ``FIND.EXE``。这正是 Git Bash 的 ``/etc/profile`` 做的事（``/usr/bin`` 排在
      继承来的 Windows PATH 之前）。
    * 命令行按 Cygwin 的规则加引号（#1204），不是 MSVC 的 ``list2cmdline``：MSYS 运行时自己
      把 Windows 命令行切回 argv，引号里的 ``\\`` 折成 ``\``、不带引号的 ``*``/``{a,b}``/``~``
      被展开、``'`` 当引号吃掉、``@文件`` 被换成文件内容。
    """
    if not _WINDOWS or not program:
        return None
    path = Path(program)
    if not path.is_absolute():
        found = shutil.which(program)
        if not found:
            return None
        path = Path(found)
    folder = path.parent
    return str(folder) if (folder / "msys-2.0.dll").is_file() else None


def resolve_bash_executable(name: str) -> str | None:
    """Resolve a Bash external command; Windows PATHEXT does not govern MSYS.

    MSYS accepts executable scripts without an extension. Its /bin and /usr/bin
    refer to the bundled runtime, not the Windows system drive.
    """
    if not _WINDOWS:
        return shutil.which(name)
    if not name or name.startswith('-'):
        return None
    value = name.replace('\\', '/')
    if value.startswith(('/usr/bin/', '/bin/')):
        candidate = Path(bash_shell()).resolve().parent / value.rsplit('/', 1)[-1]
        directories = [candidate.parent]
        leaf = candidate.name
    elif '/' in value:
        candidate = Path(name)
        if not candidate.is_absolute():
            return None
        directories = [candidate.parent]
        leaf = candidate.name
    else:
        directories = [Path(entry) for entry in os.get_exec_path()]
        leaf = name
    for folder in directories:
        for suffix in ('', '.exe') if not leaf.lower().endswith('.exe') else ('',):
            candidate = folder / (leaf + suffix)
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate.absolute())
    return None


def prepare_source(source: str) -> str:
    """Normalize statement boundaries before planning, approval or execution.

    Parse an LF *view* for row coordinates only. Copy quoted and heredoc rows
    from the original source. Transport, on-disk scripts and file tools never
    pass through this policy.
    """
    if "\r\n" not in source:
        return source
    from tree_sitter import Parser

    from shared.lib.shell_risk import _language

    lines = source.split("\n")
    crlf = {i for i, line in enumerate(lines[:-1]) if line.endswith("\r")}
    view = source.replace("\r\n", "\n")
    root = Parser(_language()).parse(view.encode("utf-8")).root_node
    protected = set()
    pending = [root]
    while pending:
        node = pending.pop()
        start, end = node.start_point.row, node.end_point.row
        if node.is_error or node.is_missing:
            raise ValueError(f"第 {start + 1} 行附近无法确认 shell 换行边界。请检查引号并用 LF。")
        if node.type in {"string", "raw_string", "ansi_c_string", "heredoc_body"}:
            protected.update(range(start, end))
        if node.type == "heredoc_redirect":
            closing = next((n for n in node.named_children if n.type == "heredoc_end"), None)
            if closing is None or not closing.text or (
                closing.end_point.row < len(lines) - 1
                and (start in crlf) != (closing.end_point.row in crlf)
            ):
                raise ValueError(f"第 {start + 1} 行的 here-document 边界不明确。请用 LF 标明起止行。")
        if node.has_error or end > start:
            pending.extend(node.children)
    for row in crlf - protected:
        if lines[row].endswith("\r\r"):
            raise ValueError(f"第 {row + 1} 行含连续回车。请用 LF 分隔语句并将数据放入引号内。")
        lines[row] = lines[row][:-1]
    return "\n".join(lines)


def prepare_for_execution(source: str) -> str:
    """Check the normalized command against the bound interpreter before approval.

    MSYS2 Bash drops literal CR in shell_getc, even inside quoted data and
    here-documents. Its argv is intact, so changing process quoting cannot
    restore those bytes. WSL uses Linux Bash even on a Windows host.
    Keep prepare_source target-independent for replay of past invocations.
    """
    command = prepare_source(source)
    if _WINDOWS and "\r" in command:
        from core import execution_target

        if execution_target.current().is_local:
            line = command.count("\n", 0, command.index("\r")) + 1
            raise ValueError(
                f"第 {line} 行仍含回车字符，Windows 原生 Git Bash 会丢弃它。"
                r"请用 LF 分隔语句。需要输出回车时可用 printf '\r'，或通过文件传入原始数据。"
            )
    return command
