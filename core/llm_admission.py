"""跨进程 LLM 并发准入（issue #426）。

退避回答的是"撞墙之后等多久"；准入回答的是"别撞墙"。这两个不是一回事：

nidy4 实测（材料 E2E，2026-08-13）：四路 orchestrator 同时起跑 + curator
dreaming 抢并发，把账户级并发位打满 —— 每个进程自己的 asyncio.Semaphore
都守得好好的，但**上限是账户级的，守卫是进程级的**，四个各自合规的进程
加起来照样打爆。llm.py 那套 5/10/20/40/80s 的 429 退避只能把撞墙摊薄，
需求超过容量时怎么退都还是撞：literature/hypothesis/curator 直接被 429
打空，一整条管线没走出第一步。

机制：按 endpoint 分组的**文件锁槽位**（flock）。同一台机器上的所有
harness 进程共享同一组槽位文件 —— 包括属于**不同 OS 用户**的进程（一台
推理机上几个研究者各跑各的，配额是那台机器的，不是某个用户的）；
acquire = 对某个槽位文件拿到排他锁，release = 释放锁。进程崩溃时 OS
自动释放 flock —— 不会留下死槽位。

只在**真正发请求**时占槽：退避睡眠在槽外进行，不占用并发位。流式调用
从发起到流耗尽全程占槽 —— 服务端的并发位就是被整个生成过程占着的，
提前放槽等于自欺。

优先级两档：
  normal —— 前台（用户在等的 run）：可用全部槽位。
  low    —— 后台代谢和资讯翻译。多个槽位时给前台预留余量。
            单槽时共享入口锁与请求槽。只有前台能在等待时保留入口锁，
            后台每次未获准就释放入口。相同优先级不保证严格先来先得。

个人版可按服务地址调整上限。未单独设置的地址沿用 HARNESS_LLM_MAX_CONCURRENT
（默认 8，显式设为 0 关闭准入）。排队时重新读取设置，在途请求正常完成。
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import random
import tempfile
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from shared.lib import filelock

log = logging.getLogger(__name__)

#: 等槽超过这个秒数打一条 warning（只打一次）——让"变慢"可诊断，
#: 而不是让用户以为卡死。
_SLOW_WAIT_WARN_S = 30.0

_ENV_CAP = "HARNESS_LLM_MAX_CONCURRENT"
_DEFAULT_CAP = 8
LIMITS_DIR_ENV = "HARNESS_LLM_ENDPOINT_LIMITS_DIR"
MAX_ENDPOINT_CAP = 128

#: 拿不到槽位时的轮询间隔（秒）。带抖动，避免多个等待者同步唤醒。
_POLL_BASE_S = 0.5

#: low 优先级给前台保留的槽位比例的分母：reserve = max(1, cap // 4)。
_RESERVE_DIVISOR = 4


@dataclass(frozen=True)
class AdmissionPolicy:
    capacity: int
    source: str


def endpoint_base(endpoint: str) -> str:
    """Use the same address as the chat client, including for provider defaults."""
    return endpoint.strip().rstrip("/").removesuffix("/v1")


def _endpoint_key(endpoint: str) -> str:
    return hashlib.sha1((endpoint_base(endpoint) or "default").encode()).hexdigest()[:12]


def _limits_dir() -> Path | None:
    directory = os.getenv(LIMITS_DIR_ENV)
    return Path(directory) if directory else None


def admission_policy(
    endpoint: str, *, configured: str | None = None, limits_dir: Path | None = None,
) -> AdmissionPolicy:
    limits_dir = limits_dir or _limits_dir()
    if endpoint and limits_dir is not None:
        path = limits_dir / _endpoint_key(endpoint)
        try:
            limit = int(path.read_text(encoding="ascii"))
            if 1 <= limit <= MAX_ENDPOINT_CAP:
                return AdmissionPolicy(limit, "endpoint")
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            log.warning("Cannot read model concurrency setting for %s", path.name)
    value = os.getenv(_ENV_CAP) if configured is None else configured
    try:
        limit = int(value) if value is not None else -1
    except ValueError:
        limit = -1
    if limit >= 0:
        return AdmissionPolicy(limit, "runtime")
    return AdmissionPolicy(_DEFAULT_CAP, "default")


def capacity(configured: str | None = None) -> int:
    """Deployment fallback for endpoints without an override."""
    return admission_policy("", configured=configured).capacity


def set_endpoint_capacity(limits_dir: Path, endpoint: str, limit: int | None) -> None:
    """Publish one override atomically so active workers never read a partial value."""
    from core.kb_history import atomic_write

    path = limits_dir / _endpoint_key(endpoint)
    if limit is None:
        path.unlink(missing_ok=True)
    elif 1 <= limit <= MAX_ENDPOINT_CAP:
        atomic_write(path, str(limit).encode("ascii"))
    else:
        raise ValueError("Model endpoint capacity is out of range")


#: 槽位目录名的版本号。**改变槽位文件的权限约定时必须 +1**：老目录和老
#: 文件的属主可能是别的用户，本进程 chmod 不动它们，只能换个名字重来 ——
#: 比要求每台部署机上有人拿 root 去清 /tmp 可靠。
_DIR_VERSION = 2

#: 槽位目录/文件的权限：目录 world-writable + sticky（和 /tmp 本身同一个
#: 约定：谁都能在里面建，只能删自己的），文件 world-writable。
_DIR_MODE = 0o1777
_FILE_MODE = 0o666

#: O_NOFOLLOW 是 POSIX-only 的加固（world-writable 目录下别顺着别人种的符号链接走）。
#: Windows 上 `os` 没有这个常量（真机 AttributeError 直接把每次 LLM 调用打挂），而槽位
#: 目录在 Windows 落在用户私有的 %LOCALAPPDATA%\afs 下、不是 world-writable，本就不需要它。
#: 用 getattr 兜底：POSIX 上是真旗标（逐字不变），Windows 上是 0（无操作）。
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

#: 同理 `os.fchmod`（按 fd 改权限）也是 POSIX-only，Windows 上没有（真机 AttributeError）。
#: 它本就是"能修则修"的尽力而为（umask 削过 / 别人用旧权限建的槽位），Windows 上槽位用户私有、
#: 不共享，省掉即可。POSIX 上是真函数（逐字不变），Windows 上是 None（跳过）。
_FCHMOD = getattr(os, "fchmod", None)


def _slots_dir(endpoint: str) -> Path:
    """endpoint → 槽位目录。按 endpoint 分组：不同 provider 各有各的配额。

    目录必须**跨 OS 用户可写**：同一台机器上的 harness 进程属于不同研究者
    （node20 上 wangd / jichaoq / nidy4 各跑各的），而配额是这台机器的推理
    服务，不是某个用户的 —— 按用户分目录等于把 #426 的病（各自合规、加起来
    打爆）从"跨进程"平移到"跨用户"。

    mkdir 的 mode 会被 umask 削掉（umask=002 → 0775 → 第二个用户 open() 直接
    EACCES，2026-08-14 node20 现场），所以创建后显式 chmod 一次。
    """
    h = _endpoint_key(endpoint)
    d = Path(tempfile.gettempdir()) / f"harness-llm-slots-v{_DIR_VERSION}-{h}"
    try:
        d.mkdir(exist_ok=True)
        os.chmod(d, _DIR_MODE)
    except OSError:
        # 目录已存在且属主是别人 → chmod EPERM。能不能用交给 _open_slot 判，
        # 这里不替它下结论。
        pass
    return d


def _open_slot(path: Path) -> IO | None:
    """打开（必要时创建）一个槽位文件，拿不到就返回 None，不抛。

    - O_NOFOLLOW（`_O_NOFOLLOW`）：目录是 world-writable 的，别顺着别人种下的符号链接走。
      Windows 上没有这个旗标、也不需要（槽位目录用户私有），退化成 0。
    - 不截断：槽位文件永远是空的，"w" 的 O_TRUNC 只是多一份写权限要求。
    - 只读兜底：flock 不挑打开模式（flock(2)：与打开模式无关）。别的用户
      用旧 umask 建下的 0644 槽位，只读也能参与竞争 —— 退回只读比放弃这个
      槽位好，后者会让两个用户各自跑满 cap。
    """
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | _O_NOFOLLOW, _FILE_MODE)
    except OSError:
        try:
            fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
        except OSError:
            return None
    if _FCHMOD is not None:
        try:
            _FCHMOD(fd, _FILE_MODE)  # umask 削过的、或别人建的旧权限，能修则修（Windows 无此调用、跳过）
        except OSError:
            pass
    try:
        return os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        return None


def _allowed_slots(cap: int, priority: str) -> range:
    """Reserve some slots for foreground work when the endpoint has spare capacity."""
    if priority == "low" and cap > 1:
        reserve = max(1, cap // _RESERVE_DIVISOR)
        return range(cap - reserve)
    return range(cap)


def _try_acquire(paths: list[Path]) -> tuple[IO | None, int]:
    """Distinguish busy slots from a failure to open any usable slot."""
    random.shuffle(paths)
    usable = 0
    for path in paths:
        fh = _open_slot(path)
        if fh is None:
            continue
        usable += 1
        try:
            filelock.acquire(fh, blocking=False)
            return fh, usable
        except OSError:
            fh.close()
    return None, usable


class LLMAdmissionUnavailable(RuntimeError):
    """The endpoint's shared admission slots could not be opened."""


def _claim(paths: list[Path]) -> IO | None:
    fh, usable = _try_acquire(paths)
    if not usable:
        raise LLMAdmissionUnavailable(
            f"Cannot open shared model concurrency slots in {paths[0].parent}"
        )
    return fh


def _slot_files(directory: Path) -> list[Path]:
    return [p for p in directory.glob("slot-*.lock") if p.stem[5:].isdecimal()]


def _held_slots(paths: list[Path]) -> int:
    """Include in-flight requests above a recently lowered limit."""
    held = 0
    for path in paths:
        fh = _open_slot(path)
        if fh is None:
            continue
        with fh:
            try:
                filelock.acquire(fh, blocking=False)
            except filelock.LockHeld:
                held += 1
    return held


async def _wait_for_slot(
    endpoint: str, priority: str, configured: str | None, limits_dir: Path | None,
) -> IO | None:
    waited_s = 0.0
    warned = False
    directory = None
    with ExitStack() as entrance:
        turn = None
        while True:
            cap = admission_policy(endpoint, configured=configured, limits_dir=limits_dir).capacity
            if cap == 0:
                return None
            if directory is None:
                directory = _slots_dir(endpoint)
            # At capacity one, keep the next turn while waiting. On a live
            # increase, stop reserving the entrance and use the larger pool.
            if cap == 1 and turn is None:
                turn = _claim([directory / "next.lock"])
                if turn is not None:
                    entrance.enter_context(turn)
            elif cap > 1 and turn is not None:
                entrance.close()
                turn = None

            if cap > 1 or turn is not None:
                paths = [directory / f"slot-{i}.lock" for i in _allowed_slots(cap, priority)]
                fh = _claim(paths)
                if fh is not None:
                    # Only probe other locks if a previous, larger limit could
                    # still be in use. Count our claim too, before sending.
                    files = _slot_files(directory) if limits_dir else []
                    if len(files) <= cap or _held_slots(files) <= cap:
                        return fh
                    fh.close()

            # A background poll may use an idle serial endpoint, but must
            # never reserve the next turn while another request is running.
            # A foreground waiter can then retain next.lock until admission.
            if priority == "low" and turn is not None:
                entrance.close()
                turn = None

            delay = _POLL_BASE_S + random.uniform(0, 0.3)
            waited_s += delay
            if waited_s >= _SLOW_WAIT_WARN_S and not warned:
                warned = True
                log.warning(
                    "LLM 并发槽位已满（cap=%d, priority=%s），本调用已排队 %.0fs "
                    "。槽位将随在途模型请求结束而释放。",
                    cap, priority, waited_s,
                )
            from core.cancellation import run
            await run(asyncio.sleep(delay), where="llm.admission")


@asynccontextmanager
async def llm_slot(
    endpoint: str, *, priority: str = "normal", configured: str | None = None,
    limits_dir: Path | None = None,
):
    """Hold a shared endpoint slot from request start through transport cleanup."""
    fh = await _wait_for_slot(endpoint, priority, configured, limits_dir or _limits_dir())
    try:
        yield fh
    finally:
        if fh is not None:
            fh.close()


def waiters_snapshot(endpoint: str) -> dict:
    """诊断用：当前占用中的槽位数 / 上限。不加锁，只探测。"""
    cap = admission_policy(endpoint).capacity
    held = _held_slots(_slot_files(_slots_dir(endpoint))) if cap else 0
    return {"capacity": cap, "held": held}
