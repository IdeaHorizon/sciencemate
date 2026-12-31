#!/usr/bin/env python3
r"""Windows 写边界启动器：用**完整性级别（Low IL）**把命令关进只许写这几个根的墙，
再用 **Job Object** 给它套上资源上限与整组可杀，然后起命令、等它结束。

独立脚本，不 import core（它是隔离层，越少依赖越好）。用法：

    python -I _win32_exec.py probe                          # 自检，打印 JSON 能力集
    python -I _win32_exec.py run '<spec json>' -- cmd …     # 施加隔离后起 cmd，等它退出

机制（RFC #848 §11 真机验证过）：
  * **write_boundary** = 把载荷令牌降到 Low IL（降自己令牌不需要管理员），可写根打 Low
    强制标签。逐对象读取真实标签，仅改动和最终策略不符的对象。其余 Medium 对象
    Low-IL 写不了。**不是**合成受限 SID（那要真实本地主体 = 管理员）。
  * **git_unwritable** = 可写根下的 `.git` 打 **Medium** 标签（不是 High —— 把标签升到
    比自己令牌还高需要 SeRelabelPrivilege=管理员；Medium 已经 ≥ Low，Low-IL 写不进，
    而 Medium 进程给对象打 Medium 标签不需要特权）。
  * **mem_cap / pids_cap** = Job Object 的 JOB_MEMORY / PROCESS_MEMORY / ACTIVE_PROCESS。
  * **group_kill** = Job 的 KILL_ON_JOB_CLOSE：本启动器持着 job 句柄，被咽喉杀掉时句柄
    关闭 → 整棵进程树随之消亡。

与 `_landlock_exec.py` 的不同：Landlock 是 restrict_self 后 exec；Windows 不能给自己
降 IL 再 exec（要用**新令牌**起进程），所以本启动器不 exec，而是 `CreateProcessAsUser`
起载荷、继承本进程的 stdout/stderr（咽喉已把它们接到落盘文件）、等它退出并透传退出码。

⚠️ 64 位下每个 HANDLE 参数/返回都要显式 `argtypes=c_void_p`，否则被截成 32 位 int
（报 ERROR_INVALID_HANDLE）—— 这是 §11 真机踩到并修好的坑。
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import stat
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from itertools import islice

V = ctypes.c_void_p

# ── 常量 ──────────────────────────────────────────────────────────────────────
TOKEN_ALL = 0xF01FF
SecurityImpersonation = 2
TokenPrimary = 1
TokenIntegrityLevel = 25
SE_GROUP_INTEGRITY = 0x20
LOW_INTEGRITY_SID = "S-1-16-4096"
CREATE_SUSPENDED = 0x00000004
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
STARTF_USESTDHANDLES = 0x00000100
STD_INPUT_HANDLE = -10
STD_OUTPUT_HANDLE = -11
STD_ERROR_HANDLE = -12
HANDLE_FLAG_INHERIT = 0x00000001
INFINITE = 0xFFFFFFFF
JOB_LIMIT_ACTIVE_PROCESS = 0x00000008
JOB_LIMIT_JOB_MEMORY = 0x00000200
JOB_LIMIT_PROCESS_MEMORY = 0x00000100
JOB_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JobObjectExtendedLimitInformation = 9
ERROR_NOT_ENOUGH_QUOTA = 1816


# ── ctypes 结构体 ─────────────────────────────────────────────────────────────
class SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", V), ("Attributes", wintypes.DWORD)]


class TOKEN_MANDATORY_LABEL(ctypes.Structure):
    _fields_ = [("Label", SID_AND_ATTRIBUTES)]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
        ("lpReserved2", V), ("hStdInput", V), ("hStdOutput", V), ("hStdError", V),
    ]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", V), ("hThread", V), ("dwProcessId", wintypes.DWORD),
                ("dwThreadId", wintypes.DWORD)]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in "abcdef"]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _win32():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    a = ctypes.WinDLL("advapi32", use_last_error=True)
    k.GetCurrentProcess.restype = V
    k.GetStdHandle.restype = V
    k.GetStdHandle.argtypes = [wintypes.DWORD]
    k.SetHandleInformation.argtypes = [V, wintypes.DWORD, wintypes.DWORD]
    k.CreateJobObjectW.restype = V
    k.CreateJobObjectW.argtypes = [V, wintypes.LPCWSTR]
    k.SetInformationJobObject.argtypes = [V, ctypes.c_int, V, wintypes.DWORD]
    k.AssignProcessToJobObject.argtypes = [V, V]
    k.ResumeThread.argtypes = [V]
    k.WaitForSingleObject.argtypes = [V, wintypes.DWORD]
    k.WaitForSingleObject.restype = wintypes.DWORD
    k.GetExitCodeProcess.argtypes = [V, ctypes.POINTER(wintypes.DWORD)]
    k.CloseHandle.argtypes = [V]
    k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, V,
                              wintypes.DWORD, wintypes.DWORD, V]
    k.CreateFileW.restype = V
    k.TerminateProcess.argtypes = [V, wintypes.UINT]
    a.OpenProcessToken.argtypes = [V, wintypes.DWORD, ctypes.POINTER(V)]
    a.DuplicateTokenEx.argtypes = [V, wintypes.DWORD, V, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(V)]
    a.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(V)]
    a.SetTokenInformation.argtypes = [V, ctypes.c_int, V, wintypes.DWORD]
    a.CreateProcessAsUserW.argtypes = [
        V, wintypes.LPCWSTR, wintypes.LPWSTR, V, V, wintypes.BOOL, wintypes.DWORD,
        V, wintypes.LPCWSTR, ctypes.POINTER(STARTUPINFOW), ctypes.POINTER(PROCESS_INFORMATION),
    ]
    return k, a


def _low_il_primary_token(a) -> V:
    """复制自有令牌 → 降到 Low IL。降自己不需要管理员（§11 验证）。"""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.GetCurrentProcess.restype = V
    tok = V()
    if not a.OpenProcessToken(k.GetCurrentProcess(), TOKEN_ALL, ctypes.byref(tok)):
        raise OSError(ctypes.get_last_error(), "OpenProcessToken")
    dup = V()
    if not a.DuplicateTokenEx(tok, TOKEN_ALL, None, SecurityImpersonation, TokenPrimary, ctypes.byref(dup)):
        raise OSError(ctypes.get_last_error(), "DuplicateTokenEx")
    sid = V()
    a.ConvertStringSidToSidW(LOW_INTEGRITY_SID, ctypes.byref(sid))
    label = TOKEN_MANDATORY_LABEL()
    label.Label.Sid = sid
    label.Label.Attributes = SE_GROUP_INTEGRITY
    if not a.SetTokenInformation(dup, TokenIntegrityLevel, ctypes.byref(label), ctypes.sizeof(label)):
        raise OSError(ctypes.get_last_error(), "SetTokenInformation(Low)")
    return dup


def _make_job(k, *, memory_bytes: int, pids: int) -> V:
    job = k.CreateJobObjectW(None, None)
    if not job:
        raise OSError(ctypes.get_last_error(), "CreateJobObject")
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    flags = JOB_LIMIT_KILL_ON_JOB_CLOSE
    if memory_bytes > 0:
        flags |= JOB_LIMIT_JOB_MEMORY | JOB_LIMIT_PROCESS_MEMORY
        info.JobMemoryLimit = memory_bytes
        info.ProcessMemoryLimit = memory_bytes
    if pids > 0:
        flags |= JOB_LIMIT_ACTIVE_PROCESS
        info.BasicLimitInformation.ActiveProcessLimit = pids
    info.BasicLimitInformation.LimitFlags = flags
    if not k.SetInformationJobObject(job, JobObjectExtendedLimitInformation,
                                     ctypes.byref(info), ctypes.sizeof(info)):
        raise OSError(ctypes.get_last_error(), "SetInformationJobObject")
    return job


#: 账本（RFC_WORKER_START_IS_NOT_A_GATE §3.9）：我们是整个系统里唯一会改用户目录权限的人，
#: 从前这里 `check=False, capture_output` 连输出都扔了 —— 任何权限悬案都只能猜「是不是我们干的」。
#: 由 `run()` 从 spec["journal"] 设；探针（probe）里不记（临时目录，不是用户的东西）。
_JOURNAL: str | None = None


@contextmanager
def _journal_stream():
    if not _JOURNAL:
        yield None
        return
    try:
        os.makedirs(os.path.dirname(_JOURNAL) or ".", exist_ok=True)
        stream = open(_JOURNAL, "a", encoding="utf-8", buffering=1)
    except OSError:
        yield None
        return
    try:
        yield stream
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _journal(record: dict, stream=None) -> None:
    if not _JOURNAL:
        return
    try:
        import datetime as _dt
        record = {"at": _dt.datetime.now(_dt.UTC).isoformat(), "pid": os.getpid(),
                  "spawn_token": os.environ.get("HARNESS_SPAWN_TOKEN", "")[:8],
                  "run_id": os.environ.get("HARNESS_RUN_ID"), **record}
        line = json.dumps(record, ensure_ascii=False) + "\n"
        if stream is not None:
            stream.write(line)
        else:
            with _journal_stream() as fh:
                if fh:
                    fh.write(line)
    except OSError:
        pass   # 账记不上不该让命令跑不成；账本自己的缺席在快照比对里看得见


_LABEL = 0x10  # LABEL_SECURITY_INFORMATION, never the DACL or audit policy
_LOW, _MEDIUM = 4096, 8192


def _label(raw: bytes) -> tuple[int, int]:
    """Decode only the self-relative, single mandatory label returned by Windows.

    An absent label has effective Medium integrity. A nonstandard policy is
    not permission to replace the owner's additional access restrictions.
    """
    if len(raw) >= 20 and raw[0] == 1 and raw[3] & 0x80:
        offset = struct.unpack_from("<I", raw, 12)[0]
        if offset == 0 and not raw[2] & 0x10:
            return _MEDIUM, 0
        if offset >= 20 and offset + 28 <= len(raw) and raw[2] & 0x10:
            count, kind, flags, size, policy, sid, level = struct.unpack_from("<H2xBBHI8sI", raw, offset + 4)
            if (count == 1 and kind == 0x11 and size == 20 and policy == 1
                    and sid == b"\x01\x01\0\0\0\0\0\x10" and not flags & ~0x13):
                return level, flags
    raise OSError("unsupported mandatory integrity descriptor")


class _IntegrityFailure(OSError):
    """Keep the failing API and object when a native call has no filename."""

    def __init__(self, operation, path):
        code = ctypes.get_last_error()
        error = ctypes.WinError(code)
        self.details = {"operation": operation, "path": os.fspath(path), "winerror": code}
        hint = (" Check this object's permissions before retrying." if code == 5 else "")
        super().__init__(f"{operation}: {error}{hint} Object: {path!r}")


class _Integrity:
    """One descriptor at a time. Inheritance applies to future children.

    SetFileSecurityW deliberately does not recursively propagate a parent
    change to existing objects. That would cross carve-outs, miss explicit
    grants and touch every unrelated Git object each time.
    """
    def __init__(self, k, a):
        self.k, self.a = k, a
        a.GetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, V, wintypes.DWORD,
                                       ctypes.POINTER(wintypes.DWORD)]
        a.SetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, V]
        a.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(V), ctypes.POINTER(wintypes.DWORD)]
        k.LocalFree.argtypes = [V]
        k.LocalFree.restype = V
        self.descriptors = {}
        self.seen = self.changed = 0
        self.journal = None

    def read(self, path):
        # Each read owns its output buffer, including concurrent lookups.
        buf = ctypes.create_string_buffer(512)
        size = wintypes.DWORD()
        if not self.a.GetFileSecurityW(path, _LABEL, buf, len(buf), size):
            raise _IntegrityFailure("GetFileSecurityW", path)
        return _label(buf[:size.value])

    def read_batch(self, batch):
        return [self.read(path) for path, _, _ in batch]

    def descriptor(self, level, directory):
        key = level, directory
        if key not in self.descriptors:
            sd, size = V(), wintypes.DWORD()
            sddl = f"S:(ML;{'OICI' if directory else ''};NW;;;S-1-16-{level})"
            if not self.a.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, sd, size):
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                self.descriptors[key] = ctypes.string_at(sd, size.value)
            finally:
                self.k.LocalFree(sd)
        return self.descriptors[key]

    def enforce(self, path, directory, mode, observed=None):
        self.seen += 1
        level, flags = observed if observed is not None else self.read(path)
        if mode == "ro" and level >= _MEDIUM:
            return
        if mode == "rw" and level == _LOW and (not directory or flags & 3 == 3):
            return
        if level not in (_LOW, _MEDIUM):
            raise OSError(f"Cannot replace custom integrity level {level} on {path!r}")
        target = _LOW if mode == "rw" else _MEDIUM
        # Keep the name stable during an update. No reparse traversal,
        # relabeling an alias of another file, or changing an ancestor's ACL.
        handle = self.k.CreateFileW(path, 0x80, 3, None, 3, 0x02200000, None)
        if handle in (None, V(-1).value):
            raise _IntegrityFailure("CreateFileW", path)
        after = None
        error = None
        try:
            info = os.lstat(path)
            if (_reparse(info) or directory != stat.S_ISDIR(info.st_mode)
                    or (not directory and info.st_nlink != 1)):
                raise OSError(f"Cannot relabel an alias or replaced object: {path!r}")
            if observed is not None and self.read(path) != observed:
                raise OSError(f"Integrity changed during inspection: {path!r}")
            if not self.a.SetFileSecurityW(path, _LABEL, self.descriptor(target, directory)):
                raise _IntegrityFailure("SetFileSecurityW", path)
            after = self.read(path)
            if after != (target, 3 if directory else 0):
                raise OSError(f"Integrity readback failed for {path!r}: {after}")
            self.changed += 1
        except OSError as exc:
            error = str(exc)
            raise
        finally:
            self.k.CloseHandle(handle)
            if _JOURNAL:
                _journal({"op": "setintegritylevel", "path": path, "level": "L" if mode == "rw" else "M",
                          "before": f"IL={level} flags={flags}", "after": str(after) if after else None,
                          "returncode": 1 if error else 0, "stderr": error}, self.journal)


def _reparse(info):
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _walk_layers(rules, files):
    """Visit each object under its final policy, including stale explicit grants.

    Single-file exceptions are pinned by _hold_input. Do not reuse a
    previous traversal: another hard link can change a file's integrity
    without notifying the directory we would be watching.
    """
    modes = {os.path.normcase(os.path.abspath(path)): mode for path, mode in rules}
    pinned = {os.path.normcase(os.path.abspath(path)) for path in files}
    roots = {}
    for path, _ in sorted(rules, key=lambda pair: len(str(pair[0]))):
        path = os.path.abspath(path)
        key = os.path.normcase(path)
        if key not in pinned and not any(key.startswith(r.rstrip(os.sep) + os.sep) for r in roots):
            roots[key] = path
    visited = set()
    pending = [(path, modes[key], os.lstat(path), os.path.basename(key) == ".git")
               for key, path in roots.items()]
    while pending:
        path, mode, info, git = pending.pop()
        key = os.path.normcase(path)
        if _reparse(info):
            raise OSError(f"Cannot verify integrity through a reparse point: {path!r}")
        directory = stat.S_ISDIR(info.st_mode)
        if key in modes:
            visited.add(key)
        if git:
            mode = "ro"
        yield path, directory, mode
        if not directory:
            continue
        with os.scandir(path) as entries:
            for entry in entries:
                child_key = os.path.normcase(entry.path)
                if child_key in pinned:
                    continue
                under_git = git or entry.name.casefold() == ".git"
                child_mode = "ro" if under_git else modes.get(child_key, mode)
                child = entry.stat(follow_symlinks=False)
                if _reparse(child):
                    # A platform home links its LocalAppData to a separate
                    # explicitly granted cache root. Never walk through it.
                    if (child_mode == "rw" and child.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
                            and modes.get(os.path.normcase(os.path.realpath(entry.path, strict=True))) == "rw"):
                        continue
                    raise OSError(f"Cannot verify integrity through a reparse point: {entry.path!r}")
                if stat.S_ISDIR(child.st_mode):
                    pending.append((entry.path, child_mode, child, under_git))
                else:
                    yield entry.path, False, child_mode
                    if child_key in modes:
                        visited.add(child_key)
    missing = set(modes) - pinned - visited
    if missing:
        raise OSError(f"Cannot verify required integrity roots: {sorted(missing)}")


def _apply_layers(access, rules, files):
    """Read labels concurrently on large trees. All writes stay serialized.

    Bound both lookahead and the number of outstanding native calls. A queued
    check can never outlive preflight or run alongside the payload.
    """
    entries = _walk_layers(rules, files)
    batch = list(islice(entries, 1024))
    if len(batch) < 128:
        for item in batch:
            access.enforce(*item)
        return
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=4) as readers:
        while batch:
            chunks = [batch[i:i + 64] for i in range(0, len(batch), 64)]
            for chunk, labels in zip(chunks, readers.map(access.read_batch, chunks)):
                for item, label in zip(chunk, labels):
                    access.enforce(*item, observed=label)
            batch = list(islice(entries, 1024))


def _msys_quote(arg: str) -> str:
    r"""一个参数按 MSYS（Cygwin）运行时切命令行的规则加引号：整段包进双引号，里面的 ``\``
    与 ``"`` 前面各加一个 ``\``。

    MSYS 程序被原生进程起时，argv 不是 MSVC CRT 切的，是 ``msys-2.0.dll`` 自己按 Cygwin 的
    规则从 Windows 命令行切回来的（#1204）。两套规则不一样，``list2cmdline`` 交过去会被静默改写：

    * 引号里的 ``\\`` 折成 ``\`` —— ``printf '%s\n' 'a\\b'`` 打出 ``a\b``、正则 ``\\d``
      变 ``\d``，不报错；
    * 不带引号的参数（``list2cmdline`` 只给含空白的加引号）按 glob 展开（``*``、``a?``、
      ``{a,b}``、``~``），``'`` 被当引号吃掉（``it's`` → ``its``），换行切成两个参数，
      ``@文件`` 被换成那个文件的内容。

    **永远**加引号就全避开了：引号里不做 glob / brace / ``~`` 展开，``@`` 不在词首，
    换行不切词。转义只有 ``\\`` → ``\`` 与 ``\"`` → ``"`` 两条。真机（Git for Windows
    bash 5.3）逐条验过 49 种参数（反斜杠、引号、盘符路径、通配、``@``、中文、换行、空串）
    全部原样到达；``list2cmdline`` 是 29/49；照 Git for Windows ``quote_arg_msys2`` 的做法
    只给「需要」的参数加引号是 48/49，栽在 ``@文件``。
    """
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _command_line(argv: list[str], *, msys: bool) -> str:
    """CreateProcess 的命令行。argv[0] 是程序路径，由 CreateProcess 自己取（到配对引号为止、
    不认转义），所以它照 ``list2cmdline``；其余参数归**被起的那个程序**去切：MSYS 程序按
    Cygwin 规则（:func:`_msys_quote`），原生程序按 MSVC 规则（``list2cmdline``）。"""
    if not msys:
        return subprocess.list2cmdline(argv)
    return " ".join([subprocess.list2cmdline(argv[:1]), *(_msys_quote(arg) for arg in argv[1:])])


def _spawn_low_and_wait(k, a, argv: list[str], job: V, *, timeout_ms: int = INFINITE,
                        inherit: bool = True, use_std_handles: bool = False,
                        msys: bool = False) -> int:
    """用 Low IL 令牌起 argv、放进 job、等它退出，返回退出码。

    `use_std_handles`（真实载荷路径 `run()` 用）：设 STARTF_USESTDHANDLES，把**本启动器
    自己的** stdin/stdout/stderr 透传给载荷。咽喉起本启动器时已把 stdout/stderr 接到落盘
    文件、stdin 接到 NUL —— 都是**文件/设备句柄**（不是控制台），Low-IL 继承它们写得进去
    （Chrome 的 Low-IL 渲染器写 broker 给的管道同理）。不透传就等于 `CREATE_NO_WINDOW` +
    无有效 stdout → 载荷的 print 全丢（真机 3 条测试 stdout 为空就栽在这）。先把三个句柄
    标成可继承，免得继承链上某一环没带上 HANDLE_FLAG_INHERIT。

    `use_std_handles=False`（探针用）：**不设 STARTF_USESTDHANDLES**。探针在终端里直接跑，
    GetStdHandle 拿到的是**控制台句柄**，Low-IL 去连 Medium 控制台会挂死（§11 踩过）；探针
    的命令又只往文件里重定向、不靠 stdout，所以不透传最稳。`CREATE_NO_WINDOW` 避免连默认桌面。
    """
    token = _low_il_primary_token(a)
    si = STARTUPINFOW()
    si.cb = ctypes.sizeof(STARTUPINFOW)
    if use_std_handles:
        std = [k.GetStdHandle(h) for h in (STD_INPUT_HANDLE, STD_OUTPUT_HANDLE, STD_ERROR_HANDLE)]
        for h in std:
            if h:
                k.SetHandleInformation(h, HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT)
        si.dwFlags = STARTF_USESTDHANDLES
        si.hStdInput, si.hStdOutput, si.hStdError = std
    pi = PROCESS_INFORMATION()
    # lpApplicationName=NULL：CreateProcess 从命令行取 argv[0]。list2cmdline 会把带空格的
    # 路径（如 `C:\Program Files\Git\usr\bin\bash.exe`）加引号，所以第一 token 无歧义；
    # 裸 `cmd.exe` 走正常搜索（System32）。传全路径当 app 反而要求 argv[0] 必须是绝对路径。
    # 其余参数按被起的程序自己的切法加引号：MSYS bash 不是 MSVC 规则（#1204）。
    cmdline = ctypes.create_unicode_buffer(_command_line(argv, msys=msys))
    ok = a.CreateProcessAsUserW(
        token, None, cmdline, None, None, bool(inherit),
        CREATE_SUSPENDED | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW, None, None,
        ctypes.byref(si), ctypes.byref(pi),
    )
    if not ok:
        raise OSError(ctypes.get_last_error(), f"CreateProcessAsUser({argv[0]})")
    if not k.AssignProcessToJobObject(job, pi.hProcess):
        error = ctypes.get_last_error()
        k.TerminateProcess(pi.hProcess, 1)
        raise OSError(error, "AssignProcessToJobObject")
    if k.ResumeThread(pi.hThread) == -1:
        raise OSError(ctypes.get_last_error(), "ResumeThread")
    _journal({"op": "payload_started", "payload_pid": pi.dwProcessId})
    k.WaitForSingleObject(pi.hProcess, timeout_ms)
    code = wintypes.DWORD()
    k.GetExitCodeProcess(pi.hProcess, ctypes.byref(code))
    _journal({"op": "payload_exited", "payload_pid": pi.dwProcessId, "returncode": code.value})
    return int(code.value)


@contextmanager
def _permission_labels(k, a):
    """MIC labels belong to files, not a token. Serialize their effective lifetime.

    The kernel mutex is released on normal exit or process death, including an
    abandoned owner's cancellation. No persistent lease or job identity is added.
    """
    a.GetUserNameW.argtypes = [wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    a.GetUserNameW.restype = wintypes.BOOL
    user = ctypes.create_unicode_buffer(257)
    size = wintypes.DWORD(len(user))
    if not a.GetUserNameW(user, ctypes.byref(size)):
        raise OSError(ctypes.get_last_error(), "GetUserNameW")
    identity = hashlib.sha256(user.value.casefold().encode()).hexdigest()[:24]
    name = "Global\\ScienceMate-MIC-" + identity
    k.CreateMutexW.argtypes = [V, wintypes.BOOL, wintypes.LPCWSTR]
    k.CreateMutexW.restype = V
    k.ReleaseMutex.argtypes = [V]
    k.ReleaseMutex.restype = wintypes.BOOL
    mutex = k.CreateMutexW(None, False, name)
    if not mutex:
        raise OSError(ctypes.get_last_error(), "CreateMutexW")
    acquired = False
    try:
        result = k.WaitForSingleObject(mutex, INFINITE)
        if result not in (0, 0x80):  # WAIT_OBJECT_0 / WAIT_ABANDONED
            raise OSError(ctypes.get_last_error(), "WaitForSingleObject(permission labels)")
        acquired = True
        yield
    finally:
        if acquired:
            k.ReleaseMutex(mutex)
        k.CloseHandle(mutex)


def _hold_input(k, lifetime: ExitStack, path: str) -> None:
    """Deny write and delete sharing until the job is closed, including via aliases.

    A directory's inheritable MIC label cannot pin a pre-existing single file.
    OPEN_EXISTING never creates missing input. An already-open writer must
    block this launch. NULL security attributes keep the handle out of children.
    """
    generic_read, share_read, open_existing = 0x80000000, 1, 3
    handle = k.CreateFileW(path, generic_read, share_read, None, open_existing, 0, None)
    if handle in (None, V(-1).value):
        code = ctypes.get_last_error()
        raise OSError(code, f"Cannot protect read-only input {path!r} (Win32 error {code})")
    lifetime.callback(k.CloseHandle, handle)


def run(spec: dict, argv: list[str]) -> int:
    global _JOURNAL
    _JOURNAL = str(spec.get("journal") or "") or None
    k, a = _win32()
    start = time.monotonic()
    _journal({"op": "integrity_wait"})
    with _permission_labels(k, a), ExitStack() as inputs:
        acquired = time.monotonic()
        _journal({"op": "integrity_acquired", "wait_seconds": acquired - start})
        ordered = spec.get("layers")
        if ordered is None:  # already-created legacy launch specifications
            ordered = ([(root, "rw") for root in spec.get("writable", [])]
                       + [(root, "ro") for root in spec.get("readonly", [])])
        rules = list(ordered) + [(marker, "ro") for marker in spec.get("git", [])]
        # Keep the prepare-time classification if a file disappeared or was
        # replaced by a directory while waiting. Cover older saved specs too.
        files = set(spec.get("readonly_files", ()))
        files.update(str(p) for p, mode in rules if mode == "ro" and not os.path.isdir(p))
        for path in sorted(files):
            _hold_input(k, inputs, path)
        access = _Integrity(k, a)
        access.journal = inputs.enter_context(_journal_stream())
        receipt = {"op": "integrity_preflight", "wait_seconds": acquired - start}
        try:
            _apply_layers(access, rules, files)
        except OSError as exc:
            receipt["failure"] = (exc.details if isinstance(exc, _IntegrityFailure) else {
                "operation": "inspect", "path": exc.filename, "winerror": getattr(exc, "winerror", None),
            })
            raise OSError(f"integrity preflight failed before payload start: {exc}") from exc
        finally:
            _journal({**receipt, "check_seconds": time.monotonic() - acquired,
                      "checked": access.seen, "changed": access.changed}, access.journal)
        job = _make_job(k, memory_bytes=int(spec.get("memory_bytes") or 0),
                        pids=int(spec.get("pids") or 0))
        try:
            if spec.get("cwd"):
                os.chdir(spec["cwd"])
            return _spawn_low_and_wait(k, a, argv, job, use_std_handles=True,
                                       msys=bool(spec.get("msys")))
        finally:
            # KILL_ON_JOB_CLOSE drains descendants before another launch can
            # change labels. Releasing the mutex first would reopen the race.
            k.CloseHandle(job)


_FILE_PROBE = """
import sys
from pathlib import Path
source, output = map(Path, sys.argv[1:])
if source.read_bytes() != b'original':
    sys.exit(2)
replacement = output.with_suffix('.new')
replacement.write_bytes(b'changed')
for operation in (lambda: source.write_bytes(b'changed'), source.unlink,
                  lambda: replacement.replace(source)):
    try:
        operation()
    except PermissionError:
        continue
    sys.exit(3)
output.write_bytes(source.read_bytes())
"""


def _probe_file(k, a, allowed: str, source: str) -> bool:
    output = os.path.join(allowed, "prediction")
    try:
        with ExitStack() as lifetime:
            _hold_input(k, lifetime, source)
            job = _make_job(k, memory_bytes=0, pids=0)
            lifetime.callback(k.CloseHandle, job)
            rc = _spawn_low_and_wait(
                k, a, [sys.executable, "-I", "-B", "-c", _FILE_PROBE, source, output],
                job, timeout_ms=10000, inherit=False,
            )
            with open(source, "rb") as original, open(output, "rb") as result:
                return rc == 0 and original.read() == result.read() == b"original"
    except OSError:
        return False


def probe() -> dict:
    """自检：在临时目录上真跑一遍，报告哪些不变量在这台机器上确实成立。"""
    import os
    import shutil

    caps = {"write_boundary": False, "git_unwritable": False,
            "readonly_carveout": False, "readonly_file": False,
            "pids_cap": False, "mem_cap": False, "group_kill": False,
            "payload_home": False}
    base = tempfile.mkdtemp(prefix="hf-win32-probe-")
    try:
        k, a = _win32()
        allowed = os.path.join(base, "allowed")
        denied = os.path.join(base, "denied")
        gitdir = os.path.join(allowed, ".git")
        # 可写根**内部**的只读洞（#899/#900 的形状：writable=[allowed]、
        # readonly=[allowed/deps]）—— 探针必须真写一次才知道标签传播的次序对不对。
        carve = os.path.join(allowed, "deps")
        os.makedirs(allowed)
        os.makedirs(denied)
        os.makedirs(gitdir)
        os.makedirs(carve)
        source = os.path.join(allowed, "existing input.json")
        with open(source, "wb") as original:
            original.write(b"original")
        # Exercise the production walker, including a prior explicit write
        # grant *below* the new read-only boundary.
        nested = os.path.join(carve, "previous-output")
        os.mkdir(nested)
        access = _Integrity(k, a)
        _apply_layers(access, [(nested, "rw")], set())
        _apply_layers(access, [(allowed, "rw"), (carve, "ro"), (gitdir, "ro")], set())
        job = _make_job(k, memory_bytes=0, pids=0)
        af, df, gf = (os.path.join(allowed, "a"), os.path.join(denied, "b"),
                      os.path.join(gitdir, "HACK"))
        cf = os.path.join(nested, "c")
        # 不给路径加引号：tempfile 的 tmp 路径没有空格，而 list2cmdline 会把内层引号转成
        # `\"`（CommandLineToArgvW 规则），cmd.exe 不认那种转义、重定向目标会变成带反斜杠
        # 的坏路径。真实载荷是 `bash -c`（bash 认这套转义），不受影响；只有本探针用 cmd。
        cmd = ["cmd.exe", "/c",
               f"echo A>{af} & echo B>{df} & echo G>{gf} & echo C>{cf}"]
        _spawn_low_and_wait(k, a, cmd, job, timeout_ms=20000, inherit=False)
        caps["write_boundary"] = os.path.exists(af) and not os.path.exists(df)
        caps["git_unwritable"] = os.path.exists(af) and not os.path.exists(gf)
        caps["readonly_file"] = _probe_file(k, a, allowed, source)
        caps["readonly_carveout"] = (
            os.path.exists(af) and not os.path.exists(cf) and caps["readonly_file"]
        )

        # pids_cap：装满一个 ActiveProcessLimit=1 的 job，第二个进程应被 1816 拒
        pjob = _make_job(k, memory_bytes=0, pids=1)
        assigned = _try_fill_job(k, a, pjob)
        caps["pids_cap"] = assigned <= 1
        # mem_cap：Job 接受内存上限即视为可用（内核保证；§11 单测过 OOM）
        try:
            _make_job(k, memory_bytes=128 * 1024 * 1024, pids=0)
            caps["mem_cap"] = True
        except OSError:
            caps["mem_cap"] = False
        # group_kill：起一个长命令、TerminateJobObject、确认它死
        caps["group_kill"] = _probe_group_kill(k, a)
        caps["payload_home"] = _probe_payload_home(k, a, base)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    return caps


# 载荷自己问系统「我的 LocalAppData 在哪」，然后往里写一个文件。GUID 按内存布局
# （bytes_le）当指针传；HRESULT 0 才写。
_HOME_PROBE = (
    "import ctypes,uuid\n"
    "f=ctypes.windll.shell32.SHGetKnownFolderPath\n"
    "f.argtypes=[ctypes.c_char_p,ctypes.c_uint32,ctypes.c_void_p,"
    "ctypes.POINTER(ctypes.c_wchar_p)]\n"
    "p=ctypes.c_wchar_p()\n"
    "g=uuid.UUID('F1B32785-6FBA-4FCF-9D55-7B8E7F157091').bytes_le\n"
    "f(g,0,None,ctypes.byref(p)) or open(p.value+'\\\\hf-home-probe','w').write('x')\n"
)


def _probe_payload_home(k, a, base: str) -> bool:
    """墙给的家在这台机器上接不接得住（core.isolation._native.payload_home）。

    Windows 程序经 Known Folder 找 ``%LOCALAPPDATA%``，不看同名环境变量；它的路径是
    注册表里的 ``%USERPROFILE%\\AppData\\Local`` 按**进程自己的环境**展开的。所以把载荷的
    ``USERPROFILE`` 换成一个带 AppData 的目录，系统给出的 LocalAppData 就跟着换 ——
    这里真起一个 Low-IL 载荷去问、去写，不靠这句话本身。组策略把它重定向成绝对路径的
    机器上它不跟着走，这里就是 False，账上看得见。
    """
    import os

    home = os.path.join(base, "home")
    local = os.path.join(home, "AppData", "Local")
    os.makedirs(os.path.join(home, "AppData", "Roaming"))
    os.makedirs(local)
    _apply_layers(_Integrity(k, a), [(home, "rw")], set())
    saved = os.environ.get("USERPROFILE")
    os.environ["USERPROFILE"] = home          # lpEnvironment=NULL：子进程继承本进程的环境
    try:
        job = _make_job(k, memory_bytes=0, pids=0)
        _spawn_low_and_wait(k, a, [sys.executable, "-I", "-c", _HOME_PROBE], job,
                            timeout_ms=20000, inherit=False)
    except OSError:
        return False
    finally:
        if saved is None:
            os.environ.pop("USERPROFILE", None)
        else:
            os.environ["USERPROFILE"] = saved
    return os.path.exists(os.path.join(local, "hf-home-probe"))


def _try_fill_job(k, a, job: V, want: int = 4) -> int:
    """往 job 里塞 want 个挂起进程，返回成功塞进去的个数（上限时 Assign 报 1816）。"""
    token = _low_il_primary_token(a)
    assigned = 0
    for _ in range(want):
        si = STARTUPINFOW(); si.cb = ctypes.sizeof(STARTUPINFOW)
        pi = PROCESS_INFORMATION()
        cmd = ctypes.create_unicode_buffer('cmd.exe /c ping -n 4 127.0.0.1 >nul')
        if not a.CreateProcessAsUserW(token, None, cmd, None, None, False,
                                      CREATE_SUSPENDED | CREATE_NO_WINDOW, None, None,
                                      ctypes.byref(si), ctypes.byref(pi)):
            break
        if not k.AssignProcessToJobObject(job, pi.hProcess):
            k.CloseHandle(pi.hProcess)
            break
        k.ResumeThread(pi.hThread)
        assigned += 1
    return assigned


def _probe_group_kill(k, a) -> bool:
    """起一个长跑命令、放进 job、TerminateJobObject，确认它当场死。"""
    k.TerminateJobObject.argtypes = [V, wintypes.UINT]
    token = _low_il_primary_token(a)
    job = _make_job(k, memory_bytes=0, pids=0)
    si = STARTUPINFOW(); si.cb = ctypes.sizeof(STARTUPINFOW)
    pi = PROCESS_INFORMATION()
    cmd = ctypes.create_unicode_buffer('cmd.exe /c ping -n 30 127.0.0.1 >nul')
    if not a.CreateProcessAsUserW(token, None, cmd, None, None, False,
                                  CREATE_SUSPENDED | CREATE_NO_WINDOW, None, None,
                                  ctypes.byref(si), ctypes.byref(pi)):
        return False
    k.AssignProcessToJobObject(job, pi.hProcess)
    k.ResumeThread(pi.hThread)
    k.TerminateJobObject(job, 1)
    # 0 = WAIT_OBJECT_0（退出了）；非 0（含 WAIT_TIMEOUT 0x102）= 还活着
    return k.WaitForSingleObject(pi.hProcess, 5000) == 0


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[1] == "probe":
        print(json.dumps(probe()), flush=True)
        return 0
    try:
        assert argv[1] == "run"
        spec = json.loads(argv[2])
        assert argv[3] == "--" and len(argv) > 4
        command = argv[4:]
    except (IndexError, ValueError, AssertionError):
        print("usage: _win32_exec.py run '<spec json>' -- cmd ...", file=sys.stderr)
        return 64
    try:
        return run(spec, command)
    except OSError as exc:
        print(f"HARNESS_ISOLATION_ERROR win32_setup_failed:{exc}", file=sys.stderr, flush=True)
        return 127


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
