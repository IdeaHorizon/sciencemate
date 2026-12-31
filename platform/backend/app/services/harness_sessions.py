"""Session-bound kept-alive Harness subprocess registry for local deployment."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Collection, Sequence
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import HARNESS_HOME_VARIABLE, data_root, settings, the_data_root, the_org_home, the_projects_home
from app.assembly import the_worker_home_has_one_tenant
from app.services.instructions import harness_home_for
from app.services.research_settings import background_curation_enabled
from app.models.execution import (
    PARKED_WAITING_FOR_HUMAN,
    REQUIRES_LIVE_RUNTIME_STATUSES,
    AttemptStatus,
    Run,
    RunAttempt,
    RunStatus,
    SessionProjection,
)
from app.models.model_backend import ModelBackendConfig
from app.models.project import AUTOMATIC_MODES
from app.models.user import User
from app.services import run_liveness as _liveness
from app.services.harness_progress import protocol_user_progress
from app.services.run_resources import ResourceWatch
from app.services.harness_runtime import (
    _drain_stderr,
    _provider_base_url,
    harness_subprocess_env,
    the_interpreter_that_runs_the_harness,
)
from app.services.model_backends import credential_is_optional, resolved_api_key, role_delivery_payload
from app.services.model_role_catalog import REASONING_ROLE
from app.services.redaction import PROTOCOL_LINE_LIMIT_BYTES
from app.services.harness_imports import harness_module
from app.services.say import SaidToAPerson

logger = logging.getLogger(__name__)

ProtocolCallback = Callable[[dict], Awaitable[None]]
SANDBOX_PROTOCOL_VERSION = 2


#: 整份呈递挂在 pause 事件的这个键下（`core.decision_offer.PAUSE_OFFER_KEY`）。
PAUSE_OFFER_KEY = "offer"


class HarnessSessionError(RuntimeError):
    """A kept-alive project session cannot satisfy an operation.

    Carries the Harness's own **machine-readable** failure identity, not just
    its prose. `platform_runtime.RequestError` calls itself "a stable,
    caller-actionable request validation failure" and the runtime already puts
    `code` / `error_type` / `details` on the wire — but this boundary used to
    read `message` and drop the rest, so every one of those codes arrived here
    as one untyped error. Downstream (`run_failures._classify`) reads
    `exc.code` first; with nothing to read it could only pick the generic
    "internal error, send it again" copy.

    A stable code that never reaches the caller is not a contract. Anything
    that wants to act on *which* failure this was would have to match the
    English sentence — the very thing the code exists to avoid.
    """

    #: Default so `getattr(exc, "code", None)` is always answerable. Subclasses
    #: that own a fixed identity (see `HarnessSessionProcessError`) override it
    #: at class level, and the constructor below never clobbers that.
    code = ""
    error_type = ""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        error_type: str | None = None,
        details: dict | None = None,
        cause: str | None = None,
    ) -> None:
        super().__init__(message)
        #: The worker's `cause`: the underlying exception's repr (`[WinError 5] …` and the
        #: path). `message` is what our code said; this is what actually happened.
        self.cause = cause or ""
        # Only assign when the caller actually supplied one: a bare
        # `HarnessSessionError("...")` must keep whatever identity its class
        # declares rather than be reset to empty.
        if code:
            self.code = code
        if error_type:
            self.error_type = error_type
        self.details = details or {}


class HarnessSessionStaleError(HarnessSessionError):
    """The process that owned a resumable pause no longer exists."""


class HarnessStartupExited(HarnessSessionError):
    """The newly spawned worker exited in initialization, before binding a turn."""

    def __init__(self, cause: HarnessSessionError, returncode: int) -> None:
        super().__init__(str(cause), code=cause.code, error_type=cause.error_type, cause=cause.cause,
                         details={**cause.details, "worker_alive": False})
        self.returncode = returncode


class ResetRefused(SaidToAPerson, HarnessSessionError):
    """现在不能清对话（正在跑 / 停在等人答的暂停上）—— 原话显示在界面上，两种语言都写。

    别的 `HarnessSessionError` 是 worker 的技术原话（英文），端点把它们当证据填进一句
    两种语言的话里（`said_of`）；这一种是平台自己说给人听的，照它自己的说。
    """


class NothingRunning(SaidToAPerson, ValueError):
    """这个会话此刻没有活着的 worker —— 插话、停止都没有人收。原话显示在界面上，两种语言都写。

    仍是 `ValueError`：`deliver` 的契约一直是「唯一合法的拒收抛 ValueError」，调用方按它接。
    """


class HarnessAnswerSupersededError(HarnessSessionError):
    """答复指向的是上一次呈递 —— run 还活着，只是它问的问题已经换了。

    与 `HarnessSessionStaleError` 分开：那个会被记账层翻成 `stale_unknown`
    （运行时丢了），而这里运行时好端端的，只是人手里那张卡过期了。
    """

    def __init__(self, *, answered: str, live: str | None) -> None:
        super().__init__(
            "This answer addresses an earlier presentation; the run has moved on "
            f"(answered {answered}, live {live or 'unknown'})"
        )
        self.answered = answered
        self.live = live


class HarnessApprovalExpiredError(HarnessSessionError):
    """答复指向的是同一操作因超时续发前的旧呈递（不是新问题顶替）。"""

    code = "approval_expired"

    def __init__(self, *, answered: str, live: str | None) -> None:
        super().__init__(
            "This approval expired and was renewed with a fresh offer "
            f"(answered {answered}, live {live or 'unknown'})"
        )
        self.answered = answered
        self.live = live


def current_pause_result(details: dict | None) -> dict | None:
    """Validate one runtime snapshot before replacing an addressable pause."""
    if not isinstance(details, dict):
        return None
    pause = details.get("current_pause_event")
    pause_id = str(details.get("current_pause_id") or "").strip()
    if (not isinstance(pause, dict) or not pause_id
            or pause_id != str(pause.get("pending_tool_call_id") or "").strip()
            or not str(pause.get("question") or "").strip()):
        return None
    return {"status": "paused", "pause_id": pause_id, "pause_event": pause,
            "pause_pending_path": details.get("current_pause_pending_path")}


class HarnessSessionProcessError(HarnessSessionError):
    """The kept-alive Harness child exited before completing an RPC."""

    code = "harness_process_exited"
    # **没有** `retryable`：能不能重试取决于它是**怎么**退出的，而这里还不知道。
    #
    # 原来这行写死 `False`，而 `run_failures.describe` 里"异常自己说了就听它的"
    # 的优先级高于文案表 —— 于是同一次失败上，文案写着「发下一条消息就从断点
    # 接着跑」、旁边的 retryable 标着 False。两句话互相拆台，而两边都不报错。
    #
    # 退出码才答得了这个问题（0 / -15 可续，-9 多半是 OOM 不可续），所以判决
    # 留给读得到退出码的那一层（`run_failures._exit_code_answer`）。

    def __init__(
        self, message: str, *, exit_code: int | None, code: str | None = None
    ) -> None:
        super().__init__(message, code=code)
        self.exit_code = exit_code


@dataclass(frozen=True, slots=True)
class AppRunBinding:
    user_id: str
    conversation_id: str
    run_id: str
    session_id: str
    sandbox_attempt_id: str = ""
    sandbox_manifest: dict | None = None
    sandbox_manifest_hash: str = ""
    research_deadline: dict | None = None
    research_context: dict | None = None
    network_review: dict | None = None

    @property
    def identity(self) -> tuple[str, str, str, str]:
        """谁、哪个会话、哪条 run 的 pause —— 答复要对上的是这四样。

        沙箱三项是 worker 自己的事实（spawn 那一刻定的），不是答复方带来的凭证；
        拿它们做相等比较，换过 release 后清单 hash 一变，一次对着正确 pause 的答复
        就被判成"没有可寻址的 pause"（2026-09-09 node20）。
        """
        return (self.user_id, self.conversation_id, self.run_id, self.session_id)


@dataclass(frozen=True, slots=True)
class PendingReview:
    """A request to reconsider exactly one live pause, without choosing for the user."""

    binding: AppRunBinding
    pause_id: str
    offer_id: str | None
    mode: str
    authorized_risk_classes: tuple[str, ...]


#: 角色 → 这次会话为它解析出的后端。key 取自 shared/model_roles.yaml。
RoleBindings = dict[str, ModelBackendConfig]


def reasoning_backend(role_bindings: RoleBindings) -> ModelBackendConfig:
    """主推理模型 —— 会话里"选模型"选的那个。

    它在 role_bindings 里是一条普通记录，没有旁路：任何"当前用哪个模型"的
    问题都从这里取，不另存一个字段。
    """
    backend = role_bindings.get(REASONING_ROLE)
    if backend is None:
        raise HarnessSessionError("No model backend is bound to the 'reasoning' role")
    return backend


def worker_context_decision(*, same_context: bool, conversation_in_flight: bool,
                            runtime_compatible: bool = True) -> str:
    """Startup context or an incompatible runtime can require replacing an idle worker.

    Models are resolved per request inside the worker, including after an
    approval answer or backend reconnection. They never enter this decision.
    """
    if same_context and runtime_compatible:
        return "reuse"
    return "defer" if conversation_in_flight else "respawn"


def _snapshot_hash(snapshot: dict | None) -> str | None:
    if snapshot is None:
        return None
    # The selected model is mutable request configuration, not worker identity.
    context = {key: value for key, value in snapshot.items() if key != "modelBackend"}
    payload = json.dumps(context, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def _paths(
    user: User, project_id: str, session_id: str
) -> tuple[Path, Path, Path, Path, str]:
    root = Path(settings.harness_root).expanduser().resolve()
    if not (root / "core" / "agent_loop.py").is_file():
        raise HarnessSessionError(
            "HARNESS_ROOT is not a valid current harness checkout",
            code="runtime_environment_broken",
        )
    python = the_interpreter_that_runs_the_harness()
    if not Path(python).is_file():
        # 常见原因：venv 的基础解释器被删（2026-08-21：anaconda 卸载后
        # .venv/bin/python 成了断链）。启动探针（probe_runtime_environment）
        # 应该在部署那一刻就抓住它 —— 走到这里说明环境是在运行期间坏掉的。
        raise HarnessSessionError(
            "HARNESS_PYTHON is not an executable file",
            code="runtime_environment_broken",
        )
    state_root = data_root("state").resolve()
    # 「这个用户的 harness home 在哪」只有一处回答 —— 平台把个人指令文件写到
    # 那底下，worker 的 `core.paths.home()` 读的也是那底下。两边各抄一行
    # `state_root / "users" / user.id`，就是写一处读另一处的老毛病。
    home_dir = harness_home_for(user.id)
    # Runtime scratch lives inside the Session worktree boundary.  It is kept
    # below .research/runtime (ignored by Git, but NOT a cache); validated artifacts and sanitized
    # Session records are committed through ProjectRepository, never copied to
    # a second hidden Project tree.
    from app.services.project_repository import get_project_repository

    worktree = get_project_repository().session_path(project_id, session_id)
    if not worktree.is_dir():
        raise HarnessSessionError("Session Git worktree is not initialized")
    # 运行时记录的落点 —— 只有 session_runtime_paths 说了算（那里也解释了
    # 为什么它不再叫 cache：git clean -xdf 会连科研过程记录一起清掉）。
    session_state = get_project_repository().session_runtime_path(project_id, session_id)
    from app.services.harness_imports import ensure_harness_importable
    ensure_harness_importable()
    from shared.lib.private_files import mkdir_private
    for directory in (state_root, home_dir, session_state):
        try:
            # 不写 mkdir(mode=0o700)：Windows 上那是只认 owner 的受保护 DACL，提权跑过一次，
            # 之后正常运行就进不了自己的家（home_marker_unreadable，#1263 诊断包）。
            mkdir_private(directory)
        except OSError as exc:
            logger.warning("cannot prepare %s for %s/%s: %s", directory, project_id, session_id, exc)
    # 「我是谁」由平台说（KB 记录的署名、按人写的算力授权都靠它）。
    from app.services.instructions import publish_identity

    # `_paths` 此前只要 `user.id`；名字和邮箱是锦上添花，不让起 worker 这件事依赖它们。
    try:
        publish_identity(str(user.id), display_name=getattr(user, "display_name", "") or "",
                         email=getattr(user, "email", "") or "")
    except OSError as exc:
        logger.warning("cannot publish identity into %s: %s", home_dir, exc)
    return root, home_dir, session_state, worktree, python


def _private_runtime_root_from(ready: dict, report: dict[str, Any]) -> Path | None:
    """ready 说 state 不持久（退到了私有临时目录）→ 它报的 runtime_root；否则 None。
    只认系统临时目录下的路径：这是 worker 自己的声明，不许把任意路径变成「可信的 state 根」。"""
    import tempfile

    capabilities = report.get("capabilities") or {}
    if capabilities.get("state_persistent") is not False:
        return None
    reported = str(ready.get("runtime_root") or "")
    if not reported:
        return None
    root = Path(reported).resolve()
    try:
        if root.is_relative_to(Path(tempfile.gettempdir()).resolve()):
            return root
    except (OSError, ValueError):
        return None
    logger.warning("worker reported a private runtime root outside the temp dir; not trusting it: %s", root)
    return None


def _child_environment(
    root: Path,
    role_bindings: RoleBindings,
) -> dict[str, str]:
    backend = reasoning_backend(role_bindings)
    base_url = _provider_base_url(backend)
    if not base_url:
        raise HarnessSessionError("Selected provider has no harness-compatible base URL")
    api_key = resolved_api_key(backend)
    if not api_key and not credential_is_optional(backend):
        # 自建端点（用户自己填了 base_url）没有 key 是正常形态，不是缺料；
        # 官方托管端点没有 key 才是真的够不到。
        raise HarnessSessionError("Selected Harness provider has no usable credential")
    # 只透传**系统**变量。所有模型凭据走 HARNESS_MODEL_ROLES 一条通道，
    # worker 启动时把它整个从 env 弹出并搬进 runtime_secrets。
    #
    # Windows 系统变量（SYSTEMROOT 等）也在放行之列 —— worker 是个 python.exe，
    # 缺了 SYSTEMROOT 连 ws2_32 / 加密 DLL 都加载不了、根本起不来。这份名单一处
    # 回答（shared.lib.platform_env），worker env 与模型 python 子进程 env 同源。
    # HARNESS_FRAMEWORK_HOME 必须透传：worker 用 core.paths 读它当数据根，后端用
    # app.config 读 PLATFORM_DATA_ROOT —— publish_the_data_root 把二者钉成同一个值
    # 并写进 os.environ。不透传的话 worker 会退回自己的**默认**根，两边分叉（POSIX
    # 上默认碰巧一致所以没暴露，Windows 上后端 %LOCALAPPDATA%\afs、worker
    # ~/.harness-framework 就是 08-21 丢 43 个会话的形状）。
    # 数据根的变量名归 config 一处回答（HARNESS_HOME_VARIABLE），不在这里裸写字面量
    # —— 后端有一道闸（test_one_answer_for_where_the_data_is）钉着「谁都别自己算数据在哪」。
    # 系统变量 + UTF-8 模式（Windows）+ PYTHONPATH 走一处回答 harness_subprocess_env；
    # 这里只点名 worker 额外要放行的 HARNESS_* 与数据根变量。（HARNESS_HOME_VARIABLE 必须
    # 透传：worker 用它读数据根，不传就退回默认根、两边分叉——08-21 丢 43 会话那形状。
    # 变量名归 config 一处回答，test_one_answer_for_where_the_data_is 钉着。）
    child_env = harness_subprocess_env(root, passthrough=(
        HARNESS_HOME_VARIABLE,
        "HARNESS_EXECUTOR", "HARNESS_ENFORCEMENT_POLICY",
        "HARNESS_ASSIGNED_GPU_UUIDS", "CUDA_VISIBLE_DEVICES", "NVIDIA_VISIBLE_DEVICES",
        "CUDA_DEVICE_ORDER",
        "HARNESS_SANDBOX_CEILING", "HARNESS_SANDBOX_NAMESPACE",
        "HARNESS_SANDBOX_EGRESS_ALLOWLIST", "HARNESS_JOBS_ROOT",
    ))
    # Only the session worker drains the local review queue. Keep probes and
    # unrelated harness subprocesses outside the configured review budget.
    if settings.harness_learning_review == "1" and settings.harness_learning_tokens_per_day > 0:
        child_env["HARNESS_LEARNING_REVIEW"] = "1"
        child_env["HARNESS_LEARNING_TOKENS_PER_DAY"] = str(settings.harness_learning_tokens_per_day)
    # Resource operations use the same authenticated service as the UI. Deliver
    # deployment configuration privately; the worker consumes it before models
    # or model-controlled subprocesses start.
    from app.services import ssh_resources
    child_env["HARNESS_ROOT"] = str(root)
    child_env["PYTHONPATH"] = os.pathsep.join((str(root), str(Path(ssh_resources.__file__).resolve().parents[2])))
    from app.services.model_backends import ENV_KEY_FIELDS
    runtime_context = {
        key: getattr(settings, key) for key in (
            "database_url", "platform_data_root", "runtime_tenant_id", "profile", "secret_key",
            "harness_bridge_enabled")}
    runtime_context["harness_root"] = str(root)
    runtime_context["model_environment"] = {
        name: getattr(settings, name, "") for name in set(ENV_KEY_FIELDS.values())}
    child_env["HARNESS_PLATFORM_RUNTIME"] = json.dumps(runtime_context)
    child_env.update(
        {
            # 权限账本在哪（RFC §3.9）：worker → 沙箱启动器，每次 icacls 记一行。诊断包收 logs/ 下的一切。
            "HARNESS_PERMISSIONS_JOURNAL": str(the_data_root() / "logs" / "permissions.jsonl"),
            "HARNESS_MODEL_ROLES": role_delivery_payload(role_bindings),
            # 瞬时故障值得扛多久。平台上的每一次 harness 调用都属于一个**可能
            # 已经跑了几小时**的会话 —— 2026-08-10 实测：一轮做完 3 个真实
            # LAMMPS 模拟的实验，死在后端 HTTP 503 上，而当时 5xx 的重试阶梯是
            # 1s/2s/4s，总共扛 7 秒。事后直接探那个端点：200，2 秒，回 pong
            # —— 它只是短暂不可用。
            #
            # 默认 60s 是给"用户在等回复"的一次性调用的；这里给 600s：已经投入
            # 几小时的 run，值得为一次后端重启等十分钟。次数上限仍在，两个闸
            # 谁先到都停。
            "LLM_RETRY_BUDGET_SECONDS": os.getenv("LLM_RETRY_BUDGET_SECONDS", "600"),
        }
    )
    # 档位不走环境变量：worker 的三个开关全部由每条请求带来的授权声明投影
    # （`session_driver.apply_autonomy`），spawn 时塞一个 HARNESS_AUTO_APPROVE 只会
    # 在第一次声明到达时被原样覆盖 —— 一个从不生效的开关不该留在这里。
    return child_env


class _WorkerHandle:
    """worker 进程本身（与 `_WorkerChannel` 对称：那是收发面，这是进程）。

    spawn 出来的有 asyncio 句柄；**接回来的只有 pid** —— 后端重启之后我们
    不是它的父进程了。两者共用同一份会话逻辑，差别收在这里。
    """

    async def wait_exit(self, timeout: float) -> bool:
        """等它退出。True = 已退出。"""
        raise NotImplementedError

    def signal_stop(self) -> None:
        return None

    def force_kill(self) -> None:
        return None

    def release(self) -> None:
        """放手：本进程退场后它接着跑。默认无事可做（接回来的本来就不归我们管）。"""
        return None

    @property
    def alive(self) -> bool:
        raise NotImplementedError


class _ChildOwnedByTheOS:
    """一个**操作系统的**子进程，外加 asyncio 的三根流。

    ## 为什么不用 `asyncio.create_subprocess_exec`

    区别只有一个词：**谁拥有它**。那条路把孩子交给事件循环的 subprocess
    transport，而 transport 收摊时会 `kill()` 还活着的孩子
    （`BaseSubprocessTransport.close()`，`__del__` 也走这一步）。于是"放手"
    只能去改 transport 的私有状态 `_closed` —— 而那个属性**只有 stdlib 的
    asyncio 有**。

    生产跑的是 uvloop（`UVProcessTransport` 没有 `_closed`）：

        AttributeError: 'uvloop.loop.UVProcessTransport' object has no attribute '_closed'
        ERROR:    Application shutdown failed. Exiting.

    node20 的 backend.log 里这一对出现了 **9 次** —— 每一次后端关机都是。而
    `detach_all` 是顺序循环，第一个 worker 抛出就把后面所有 worker 的 detach
    一起带走：PR#784 那条「部署放手不杀 worker」的保证，在生产上从来没生效过
    （2026-09-16 那次部署：23 个 worker 进去，20 个出来）。

    `subprocess.Popen` 不拥有孩子 —— 它的 `__del__` 只在还没 wait 时警告一句，
    从不 kill。所以"放手"退化成"关掉我们这头的管道"：公开 API，两种事件循环、
    两个平台同一个结果。**判据也随之不再依赖事件循环** —— 这才是这次故障的根：
    钉住 `release()` 的那条测试跑在 asyncio 上，而生产跑在 uvloop 上，
    于是它一直绿、生产一直坏（[[feedback_criterion_must_not_depend_on_the_environment]]）。

    对外的面与 `asyncio.subprocess.Process` 一致（`pid` / `returncode` /
    `wait()` / `kill()` / `stdin` / `stdout` / `stderr`），所以下游
    （`_PipeChannel`、`_drain_stderr`、`_connect_control_address` 的
    `still_starting`）一个字都不用改。
    """

    def __init__(self, popen: subprocess.Popen, *, stdin, stdout, stderr,
                 pipe_transports: list) -> None:
        self._popen = popen
        self.stdin = stdin
        self.stdout = stdout
        self.stderr = stderr
        self._pipe_transports = pipe_transports

    @property
    def pid(self) -> int:
        return self._popen.pid

    @property
    def returncode(self) -> int | None:
        return self._popen.poll()

    async def wait(self) -> int:
        """等它退出。`Popen.wait` 是阻塞调用，所以放线程里 —— 事件循环不停。"""
        return await asyncio.to_thread(self._popen.wait)

    def kill(self) -> None:
        self._popen.kill()

    def close_pipes(self) -> None:
        """关掉我们这头的三根管道。**这就是"放手"的全部。**

        worker 那头读到 EOF，我们这头不再有任何东西引用它的 fd；进程本身归
        操作系统，本后端退场与它无关。
        """
        for transport in self._pipe_transports:
            with suppress(Exception):
                transport.close()
        for stream in (self._popen.stdin, self._popen.stdout, self._popen.stderr):
            if stream is not None:
                with suppress(Exception):
                    stream.close()


def _popen_with_pipes_this_loop_can_read(argv: list[str], **kwargs) -> subprocess.Popen:
    """起进程，三根管道做成**本平台的事件循环接得上的形状**。

    `subprocess.PIPE` 给的东西，两个平台不是一回事：

    * POSIX：匿名管道的 fd。selector 循环 `select()` 它就行，`subprocess.Popen`
      给什么都能接。
    * Windows：proactor 循环把管道**注册进 IOCP**
      （`CreateIoCompletionPort(obj.fileno(), ...)`，见 `asyncio/windows_events.py`），
      所以它要的是 **overlapped 打开的管道 HANDLE**；而 `subprocess.Popen` 的
      `.stdin/.stdout/.stderr` 是架在 CRT **fd** 上的文件对象。把 fd 当 HANDLE 递给
      `CreateIoCompletionPort`，Windows 当场
      `OSError: [WinError 6] 句柄无效` —— 这就是 0.5.x 桌面版**每一轮**都失败的原因
      （`connect_write_pipe` 那一步同步抛出 → spawn 失败 → 整轮失败）。

    stdlib 里做这件事的现成件是 `asyncio.windows_utils.Popen`：`CreateNamedPipe` +
    `FILE_FLAG_OVERLAPPED`，父这头包成 `PipeHandle`（`fileno()` 返回真 HANDLE）。
    `asyncio.create_subprocess_exec` 在 Windows 上走的也正是它 —— 也就是说
    PR#1040 换成裸 `subprocess.Popen` 时，**顺手丢掉的就是这一层**：那次要换掉的是
    「谁拥有这个孩子」（transport 收摊会 kill），不是「管道长什么样」。这里只把管道
    那一层要回来：`windows_utils.Popen` 是 `subprocess.Popen` 的**子类**，
    `wait/kill/poll` 与 `__del__` 全是 `subprocess` 的，[[孩子归操作系统]] 那套语义
    一个字不变。

    为什么不改成"Windows 上退回 `asyncio.create_subprocess_exec`"：那等于把 PR#1040
    修好的东西在一个平台上原样退回去 —— 关机时 transport 照样 kill worker。
    一个平台一条路，两条路就有两种关机语义。
    """
    if sys.platform == "win32":
        from asyncio import windows_utils

        return windows_utils.Popen(  # noqa: S603 - argv 由本模块拼装，不经用户输入
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            bufsize=0, **kwargs,
        )
    return subprocess.Popen(  # noqa: S603 - argv 由本模块拼装，不经用户输入
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        bufsize=0, **kwargs,
    )


async def _spawn_child_owned_by_the_os(
    argv: list[str], *, cwd: str, env: dict, limit: int, **popen_kwargs
) -> _ChildOwnedByTheOS:
    """spawn 一个不归事件循环管的子进程，并把它的三根管道接成 asyncio 流。"""
    loop = asyncio.get_running_loop()
    popen = _popen_with_pipes_this_loop_can_read(
        argv, cwd=cwd, env=env, **popen_kwargs)
    transports: list = []

    async def _reader(pipe) -> asyncio.StreamReader:
        stream = asyncio.StreamReader(limit=limit, loop=loop)
        transport, _ = await loop.connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(stream, loop=loop), pipe)
        transports.append(transport)
        return stream

    try:
        stdout = await _reader(popen.stdout)
        stderr = await _reader(popen.stderr)
        write_transport, write_protocol = await loop.connect_write_pipe(
            lambda: asyncio.streams.FlowControlMixin(loop=loop), popen.stdin)
        transports.append(write_transport)
        stdin = asyncio.StreamWriter(write_transport, write_protocol, None, loop)
    except BaseException:
        # 接管道这一步失败了，孩子还在 —— 别把一个没人管的进程留在机器上。
        with suppress(Exception):
            popen.kill()
        raise
    return _ChildOwnedByTheOS(popen, stdin=stdin, stdout=stdout, stderr=stderr,
                              pipe_transports=transports)


class _SpawnedWorker(_WorkerHandle):
    """我们自己 spawn 的：有 asyncio.subprocess 句柄。"""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process

    @property
    def alive(self) -> bool:
        return self.process.returncode is None

    async def wait_exit(self, timeout: float) -> bool:
        try:
            await asyncio.wait_for(self.process.wait(), timeout=timeout)
            return True
        except TimeoutError:
            return False

    def force_kill(self) -> None:
        with suppress(ProcessLookupError):
            self.process.kill()

    def release(self) -> None:
        """放手：关掉我们这头的管道，孩子归操作系统。

        这里曾经还有一行 `transport._closed = True` —— 全后端唯一一处碰事件
        循环私有属性的地方，用来让 asyncio 的 transport 收摊时别 kill 孩子。
        它在 uvloop 上直接抛 AttributeError（生产 9 次关机全中），把
        `detach_all` 整个循环带走。现在孩子根本不归事件循环拥有
        （`_ChildOwnedByTheOS`），这一行连同它背后那个问题一起没有了。
        """
        self.process.close_pipes()


class _ReattachedWorker(_WorkerHandle):
    """后端重启后接回来的：只有 pid。

    "还活着吗"必须**现算**（问进程），不能读一个可能陈旧的记录 —— 拿陈旧
    数字去杀进程，杀掉的是无辜的那个（PR#438 的通则：不可撤销的事发生前，
    别把判据建在记录上）。身份判据与 reap 同一份 `_process_is_a_runtime_worker`。
    """

    def __init__(self, pid: int) -> None:
        self.pid = pid

    @property
    def alive(self) -> bool:
        return _process_is_a_runtime_worker(self.pid)

    async def wait_exit(self, timeout: float) -> bool:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if not self.alive:
                return True
            await asyncio.sleep(0.1)
        return not self.alive

    def signal_stop(self) -> None:
        harness_module("shared.lib.process_control").terminate(self.pid)

    def force_kill(self) -> None:
        harness_module("shared.lib.process_control").kill(self.pid)


class _WorkerChannel:
    """与 worker 的收发面。**管道和 socket 的唯一差别就在这里。**

    RPC 分发一个字不分叉 —— `_rpc_locked` 只跟这个接口打交道
    （"调它，别再实现一遍"）。
    """

    async def send_line(self, line: str) -> None:
        raise NotImplementedError

    async def read_line(self) -> bytes:
        raise NotImplementedError

    def close(self) -> None:
        return None

    async def let_go(self, timeout: float) -> bool | None:
        """放手（本后端退场、会话不退场），并说出对面有没有**确认**它放开了我们。

        True = 确认了；False = 等到上限也没确认；None = 这条传输没有回执可等
        （老 stdio：关掉 stdin 就是 EOF，worker 跑完队列自己退场）。
        """
        self.close()
        return None


class _PipeChannel(_WorkerChannel):
    """老路：worker 的 stdin/stdout。后端一死管道 EOF，worker 跟着走。"""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self._process = process

    @property
    def usable(self) -> bool:
        return self._process.stdin is not None and self._process.stdout is not None

    async def send_line(self, line: str) -> None:
        assert self._process.stdin is not None
        self._process.stdin.write(line.encode())
        await self._process.stdin.drain()

    async def read_line(self) -> bytes:
        assert self._process.stdout is not None
        return await self._process.stdout.readline()

    def close(self) -> None:
        if self._process.stdin is not None:
            self._process.stdin.close()


class _SocketChannel(_WorkerChannel):
    """新路：unix socket。**后端可以死而复生，worker 原地等下一个。**

    这是"部署不再杀科研"的后端半边：连接不再是 worker 的生命线，只是
    这一次对话的收发面。断了就断了，worker 那头把转发面摘掉继续跑
    （事件照落 events.jsonl），新后端接回来按偏移补齐。
    """

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer
        self.observer_id = ""

    @property
    def usable(self) -> bool:
        return not self._writer.is_closing() and not self._reader.at_eof()

    async def send_line(self, line: str) -> None:
        self._writer.write(line.encode())
        await self._writer.drain()

    async def read_line(self) -> bytes:
        return await self._reader.readline()

    def close(self) -> None:
        with suppress(Exception):
            self._writer.close()

    async def let_go(self, timeout: float) -> bool | None:
        """放手握手：只关我们的写端，等 worker 把连接关掉 —— 那一下 EOF 就是它的回执。

        ## 为什么要等这一下（#1253）

        以前放手 = 直接关连接、立刻返回。worker 那头什么时候处理完这次断开，
        没人知道；下一个后端（或者同一个进程里马上来的接回）赶在它处理完之前
        连进来，就撞进 worker 的「放手」与「接手」交错的窗口 —— 新连接接上了，
        回话却被旧连接的善后摘进了 /dev/null，status 探针等满 10 秒，「放开之后
        接不回来」（CI `-n 6` 下两次）。

        worker 现在把放手做成一个动作：读到 EOF 后在同一把锁里摘掉这根连接、
        转发面置空、记下"没人看"，**最后**才挂断
        （`platform_runtime._ConnectionRequestSource._drop`）。所以这边读到 EOF
        = 它已经放开了我们、只等下一个后端。放手的那一刻因此是一个**被确认的
        事实**，而不是"连接关了，大概它也知道了"。

        有界：等不到（worker 被饿住、卡在别处）就照旧关掉返回 False。这不会把
        下一个后端弄丢 —— worker 那头放手与接手互斥，晚到的 EOF 摘不掉已经接上
        的新连接 —— 只是"它放开了"这件事没有被确认，值得留一行日志。

        被 reset 也算确认：对面关连接时它的接收缓冲里还有没读的字节，内核回的就
        是 RST 而不是 FIN —— 无论哪种，那根连接在它那头已经没了。

        我们这头的 transport 已经在关（连接早就断了）就不握手：分不清是谁关的，
        如实报"没确认"。也不能硬做 —— uvloop 对已关的 transport `write_eof()`
        直接抛 RuntimeError，而生产跑的正是 uvloop。
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        try:
            if self._writer.is_closing() or not self._writer.can_write_eof():
                return False
            self._writer.write_eof()
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return False
                # 放手途中它说的话（事件早已落盘）读掉丢弃 —— 这里只等 EOF。
                if not await asyncio.wait_for(self._reader.read(65536), timeout=remaining):
                    return True
        except TimeoutError:
            return False
        except ConnectionError:
            return True
        except OSError:
            return False
        finally:
            self.close()


async def reattach_session(
    project_id: str,
    session_id: str,
    *,
    owner_user_id: str,
) -> _ProjectHarnessSession | None:
    """接回一个**还活着**的 worker。接不上 → None（照旧走判无主那条路）。

    ## 判据全部现算，一条都不读陈旧记录

      1. 这个 session 的注册表行在不在（行的**位置**就绑定了身份 —— 它写在
         这个 session 自己的 state 目录里，锁着 flock）；
      2. 行里的 pid 现在是不是一个真的 runtime worker（与 reap 同一份判据）；
      3. 行里有没有 control_socket（stdio 老 worker 接不回来，如实认了）；
      4. socket 连得上（accept 线程独立于命令循环，**跑轮中也答得上**）；
      5. 它说得出自己在干什么 —— 活动自报，或者（老 worker）一次 status RPC。

    ## 体检不能是一次 RPC（2026-08-23 修）

    这里原来无条件发 `op=status` 并等 10 秒。而 worker 的命令循环在一轮
    正在跑时是**堵住的**（`await session.turn(...)` 一跑几小时，命令面多路
    复用是 P1 的事）—— 于是：

        正在跑一个几小时实验的 worker → status 超时 → 接不回来 → 判无主
          → 启动对账把它 SIGTERM 掉

    也就是说，这条恢复路径**恰好在它存在的那个场景里失效**：闲着的 worker
    接得回来，正在做研究的接不回来。P0 承诺的"部署不打断科研"因此从来没有
    真正成立过。

    正解是让体检问**现场落下的事实**，而不是问一个可能没空回答的进程：
    活动文件由 worker 自己写（拿到 session 锁之后才存在 = 它必然已 init），
    带心跳租约（`working` 静默太久会衰减成 `unknown`）。跑轮中它照样是新鲜的
    —— 因为心跳挂在事件产出上，而跑轮中事件最多。

    老 worker 不写这个文件，对它们保留原来的 status 探针（**短超时**，
    因为它答不上来这件事本身就是信息）。

    ## 接回来要连绑定一起接

    只把 socket 接回来是半截的：`session.binding` 是内存对象，后端一重启就
    没了，于是 `live_binding()` 返回 None，`mark_orphaned_harness_runs` 照旧
    把这条 run 判成无主 **并把刚接回来的 worker 杀掉**。接回来的下一秒被自己
    人杀死，比接不回来更难查。

    绑定的真相源因此必须落在进程外：派活时由 App Server 随命令送给 worker，
    worker 写进自己的活动文件。谁在跑、为谁跑，答案在**干活的那个进程**手里。
    """
    from app.services.session_event_log import registry_row

    lock_path = _session_lock_path(project_id, session_id)
    if lock_path is None or not lock_path.is_file():
        return None
    row = registry_row(lock_path)
    if int(row.get("sandbox_protocol_version") or 0) != SANDBOX_PROTOCOL_VERSION:
        return None
    pid = row.get("pid")
    control_address = str(row.get("control_socket") or "").strip()
    if not isinstance(pid, int) or pid <= 1 or not control_address:
        return None
    if not _process_is_a_runtime_worker(pid):
        return None

    try:
        # 注册表行里存的是**真实**地址（worker 绑好后写的，unix 路径或 tcp:host:port）。
        # spawn_token 也在行里 —— tcp 环回握手认它。
        # 接回来的 worker 可能是**上一个 release** 的。协议 v2 起命令面握手
        # 双向、两种传输都做；v1 的 worker 在 unix 上不认识 hello 那一行，把
        # 它塞进去等于往命令流里注入一条它读不懂的请求。
        #
        # 版本从注册表行读 —— worker 自己写的事实，不是猜。缺字段的老记录
        # 读侧必须容忍（注册表是增量演进的），所以默认按 v1 处理。
        worker_protocol = row.get("protocol_version")
        speaks_handshake = isinstance(worker_protocol, int) and worker_protocol >= 2
        if not speaks_handshake:
            logger.info(
                "Adopting a worker that predates the control handshake "
                "(protocol_version=%r) — connecting without it", worker_protocol,
            )
        channel = await _connect_control_address(
            control_address,
            spawn_token=str(row.get("spawn_token") or ""),
            timeout_seconds=3.0,
            handshake=speaks_handshake,
        )
    except (HarnessSessionError, OSError):
        return None

    session = _ProjectHarnessSession(
        project_id=project_id,
        session_id=session_id,
        owner_user_id=owner_user_id,
        platform_context_hash=None,
        process=None,
        stderr_task=None,
        provider_secrets=(),
        spawn_token=str(row.get("spawn_token") or ""),
        channel=channel,
        worker=_ReattachedWorker(pid),
        model_binding_scope=str(row.get("model_binding_scope") or "worker"),
    )

    # Busy and paused workers reattach from their activity without a status
    # handshake. Older registry rows have no approval capability declaration.
    session.legacy_approval_worker = row.get("supports_review_pending") is not True
    session.legacy_research_worker = row.get("supports_continuous_research") is not True
    session.supports_science_goal = row.get("supports_science_goal") is True
    session.supports_mount_identity = row.get("supports_mount_identity") is True
    session.supports_idle_retirement = row.get("supports_idle_retirement") is True
    activity = read_worker_activity(project_id, session_id)
    if activity is None:
        # 老 worker（不写活动文件）：退回 status 探针。它跑轮中答不上来，
        # 于是那种 worker 仍然接不回来 —— 如实认了，不假装接上。
        status = await _probe_worker_status(session)
        if status is None or not status.get("initialized"):
            channel.close()
            return None
        session.reattached_status = status
        return session

    if activity.state == "idle":
        # 闲着 = 命令循环空着 = 问得动。多一层现场核对没有代价，而"活动文件
        # 说闲着、进程其实答不上话"是一个我们想知道的分歧。
        status = await _probe_worker_status(session)
        if status is None:
            channel.close()
            return None
        session.reattached_status = status
    else:
        session.reattached_status = {
            "initialized": True,
            "from_activity": True,
            "state": activity.state,
            "declared": activity.declared,
            "turn_id": activity.turn_id,
        }

    _restore_binding_from_activity(session, activity)
    return session


async def _replay_worker_events(
    db: AsyncSession, *, run: Run, owner_user_id: str, request_id: str,
    terminal_result: dict | None = None,
) -> None:
    """把这条 run 在"后端不在"那段时间里产生的持久事实补进库（P0-3）。

    只补本次 RPC。会话日志还包含其他 run 未入库的记录，不能靠去重判归属。
    """
    from app.services.attempts import latest_attempt_no
    from app.services.execution_ingest import (
        DecisionAuthoritySnapshot,
        ExecutionIngestService,
        IngestContext,
    )
    from app.services.session_event_log import registry_row
    from app.services.session_event_replay import replay_missed_events

    lock_path = _session_lock_path(run.project_id, run.session_id)
    if lock_path is None:
        return
    events_path = str(registry_row(lock_path).get("events_path") or "").strip()
    if not events_path:
        return  # 老 worker 没落过盘 —— 那段历史确实不存在，别假装补得回来
    context = IngestContext(
        tenant_id=run.tenant_id,
        workspace_id=run.workspace_id,
        project_id=run.project_id,
        session_id=run.session_id,
        run_id=run.id,
        attempt_no=await latest_attempt_no(db, run.id) or 1,
        actor_user_id=owner_user_id,
        decision_authority=DecisionAuthoritySnapshot(
            authority_type="initiating_user",
            authority_subjects=(owner_user_id,),
            required_approval_count=1,
            action_set_version="harness-normal-v1",
            policy_snapshot_id="local-runtime-v1",
        ),
    )
    report = await replay_missed_events(
        db,
        service=ExecutionIngestService(),
        context=context,
        events_path=events_path,
        request_id=request_id,
        run_created_at=run.created_at,
    )
    if report.worth_logging:
        logger.warning(
            "Replayed worker events for run %s: %d ingested, %d already known, %d skipped, "
            "%d malformed line(s), %d failed",
            run.id, report.ingested, report.already_known, report.skipped,
            report.malformed, report.failed,
        )
    if report.failed:
        # A matching worker result is independent proof of cancellation.
        # Missing history must never promote a run to successful completion.
        if terminal_result is not None and terminal_result.get("status") == "cancelled":
            terminal_result["_transcript_incomplete"] = True
            return
        raise HarnessSessionError(
            "The execution history still contains an uncommitted source record",
            code="harness_transcript_ingest_failed", error_type="TranscriptIngestError",
            details={"failed_records": report.failed, "safe_to_resubmit": False},
        )


def terminal_result_on_disk(run: Run) -> tuple[dict | None, str]:
    """这条 run 的终止 result 在不在 events.jsonl 里 —— worker 在没人听时跑完了（#785）。

    返回 `(result.data, request_id)`；没有 → `(None, "")`。

    判据：文件里**最后一条** `result` 事件（会话面严格串行，最后一条就是最近
    一轮的），且它的时间在这条 run 建行**之后** —— 否则它属于上一轮，这条 run
    的派发压根没送到 worker。大 payload 在落盘前被外置成引用（P0-7），取回来
    时按引用提货。

    放在这里而不是执行层：启动对账（`mark_orphaned_harness_runs`）判"无主"之前
    要先问一句"它是不是跑完了只是没人记账"，那一步在这个模块里。
    """
    last = terminal_event_on_disk(run)
    return (last["data"], str(last.get("request_id") or "")) if last else (None, "")


def terminal_event_on_disk(run: Run, *, request_id: str = "") -> dict | None:
    """Only a known RPC may claim an error, which could belong to a control call."""
    from app.services.session_event_log import (
        emitted_since,
        names_another_run,
        registry_row,
        reverse_control_events,
    )

    lock_path = _session_lock_path(run.project_id, run.session_id)
    if lock_path is None:
        return None
    events_path = str(registry_row(lock_path).get("events_path") or "").strip()
    if not events_path or not Path(events_path).is_file():
        return None
    for _, record in reverse_control_events(Path(events_path)):
        rpc = record.get("request_id")
        if request_id and rpc != request_id:
            continue
        kind = record.get("type")
        if kind == "started" and request_id:
            # The matching RPC is still open. Its terminal must follow its start.
            return None
        if kind == "result" and isinstance(record.get("data"), dict):
            if names_another_run(rpc, run.id):
                continue
        elif not (request_id and kind == "error"):
            continue
        if not emitted_since(record.get("at"), run.created_at):
            return None
        return _materialize_event_blobs(record)
    return None


def _materialize_event_blobs(value: Any) -> Any:
    """把事件日志里的引用（P0-7 外置的大 payload）换回内容。

    提货单的形状只有 `core.event_blobs` 一份定义，经契约桥取；提不到货
    （被 drop / 文件没了）就留引用原样 —— 它自己说得出自己是什么。
    """
    from app.services.harness_contract import HarnessContractUnavailable, event_blobs

    try:
        blobs = event_blobs()
    except HarnessContractUnavailable:
        return value
    if blobs.is_reference(value):
        path = value.get("path")
        if isinstance(path, str) and path:
            try:
                return Path(path).read_text(encoding="utf-8")
            except OSError:
                return value
        return value
    if isinstance(value, dict):
        return {key: _materialize_event_blobs(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_materialize_event_blobs(item) for item in value]
    return value


async def _probe_worker_status(session: _ProjectHarnessSession) -> dict | None:
    """问一句"你还在吗、在干什么"。答不上来 → None。

    超时取 10 秒：这条探针只对**闲着的** worker 有意义，闲着的 worker 答得
    是即时的。等更久换不来更多信息，只会把启动对账拖长。
    """
    try:
        status = await session._rpc_locked(
            {"op": "status", "request_id": f"reattach-{uuid4().hex}"},
            terminal_types={"status"},
            on_progress=_noop_callback,
            on_protocol_event=_noop_callback,
            timeout_seconds=10,
            conversation=False,
        )
        if int(status.get("sandbox_protocol_version") or 0) != SANDBOX_PROTOCOL_VERSION:
            return None
        session.legacy_approval_worker = status.get("supports_review_pending") is not True
        session.legacy_research_worker = status.get("supports_continuous_research") is not True
        session.supports_science_goal = status.get("supports_science_goal") is True
        session.supports_mount_identity = status.get("supports_mount_identity") is True
        session.supports_idle_retirement = status.get("supports_idle_retirement") is True
        return status
    except (HarnessSessionError, OSError, asyncio.IncompleteReadError):
        return None


def _restore_binding_from_activity(session: _ProjectHarnessSession, activity) -> None:
    """把"这条 run 还有主"这件事重新变成真的。

    绑定四个字段缺一不可 —— 缺了就不是一条能用的绑定，宁可不装（下游
    `binding.run_id == run.id` 会如实不匹配），也不要装一条半截的：
    挂错 run 比不挂更难查。

    停在问题上的那种还要把 pause 状态一起接回来，否则 `paused_binding()`
    返回 None，用户的答复会被当成新一轮 —— 那条 pause 就永远等不到人了。
    """
    binding = activity.app_binding if isinstance(activity.app_binding, dict) else {}
    fields = {key: str(binding.get(key) or "") for key in
              ("user_id", "conversation_id", "run_id", "session_id")}
    if all(fields.values()):
        session.binding = AppRunBinding(
            **fields,
            sandbox_attempt_id=str(binding.get("sandbox_attempt_id") or ""),
            sandbox_manifest=(
                dict(binding["sandbox_manifest"])
                if isinstance(binding.get("sandbox_manifest"), dict)
                else None
            ),
            sandbox_manifest_hash=str(binding.get("sandbox_manifest_hash") or ""),
            research_deadline=binding.get("research_deadline"),
        )
    if activity.state == "waiting_human":
        session.paused = True
        session.pause_id = str(activity.detail.get("pause_id") or "") or None
        session.offer_id = str(activity.detail.get("offer_id") or "") or None
        raw_expired = activity.detail.get("expired_offer_ids")
        session.expired_offer_ids = (
            tuple(str(item) for item in raw_expired if str(item).strip())
            if isinstance(raw_expired, list)
            else ()
        )
    # 在飞那一轮的身份（P0-4 另一半，issue #785）：worker 自报 working / parked
    # 时 `turn_id` 就是它正在跑的那次 RPC 的 request_id。接回来只装 binding 而
    # 不记这个 id，等于知道"它在为谁跑"却不知道"它在跑哪一轮" —— 那一轮的
    # 后续事件与终止 result 就没有人接。判据看 **declared**（worker 自己说的），
    # 不看被租约衰减过的 state：一个跑着几小时实验、心跳静默过久的 worker
    # 会被读成 unknown，但它在跑的那一轮仍然是那一轮。
    if activity.declared in ("working", "parked") and activity.turn_id:
        session.inflight_request_id = str(activity.turn_id)


def _addressing():
    """地址规则的那一份（`core.worker_addressing`，经 harness_contract 桥）。"""
    from app.services.harness_contract import worker_addressing

    return worker_addressing()


class _ControlHandshakeRejected(HarnessSessionError):
    """连上了，但那头不认我们 —— 不是"还没起来"，重试没有意义。

    `code` 与"连不上"共用 `harness_worker_unreachable`：对用户来说这两件事是
    同一件 —— 平台没能和这一轮的执行进程接上话，重发会重新起一个。分成两个
    code 只会多一句同义的文案（`run_failures._COPY` 的加条判据）。
    """

    code = "harness_worker_unreachable"


#: 等 worker 回执的上限。握手是一次 readline，几毫秒的事；给足一秒是为了
#: 机器忙的时候不误判，但**必须有界**——没有界的等待就是把"连错了"熬成
#: "卡住了"，而后者在现场看不出成因。
_HANDSHAKE_TIMEOUT_S = 1.0

#: `op=terminate` 得到 `terminated` 之后，给 worker 自己退场的时间（存盘、摘转发面、
#: 收走 socket 文件）。超过就按老规矩 SIGTERM → SIGKILL。
_GRACEFUL_EXIT_WAIT_S = 5.0

#: 放手时等 worker 回执（它把连接关掉）的上限。正常是毫秒级的事 —— 它的读线程
#: 一直挂在这根连接上；给到两秒是为了机器忙时不误判。`detach_all` 并发放手，所以
#: 这是整个关机多出来的**最坏**时间，不按 worker 个数累加。
_RELEASE_ACK_TIMEOUT_S = 2.0


async def _say_hello(reader, writer, *, spawn_token: str, address: str,
                     resume_observer_id: str = "") -> str:
    """报出身份并**等一句回执**。

    以前这一步只在 TCP 上做，而且是**单向**的：写完 hello 就当连上了，从不看
    对面认不认。于是握手对不上时两边都不报错 —— 后端把 turn 写进一条马上要
    被关掉的连接，真正的 worker 一直没人接，60 秒宽限到点自己收摊，用户读到
    "执行进程中途退出了"，而事件流里一个字都没有（2026-09-15 现场）。

    单向的握手不是握手，是自言自语。

    这一句回执同时回答了另一个方向的问题：**路径不是身份**。命令面地址由
    (project, session) 算出来，每一代 worker 都绑同一个路径 —— 连"成功"只证明
    路径上有个 socket，可能是上一代还没退干净的监听。对面按自己的 token 认我们，
    认不出就 `hello_rejected`：我们据此知道"这不是我们 spawn 的那个"，不必再
    反过来盘问它一次（同一个问题两处各问一遍，迟早分叉）。
    """
    hello = {"op": "hello", "spawn_token": spawn_token}
    if resume_observer_id:
        hello["resume_observer_id"] = resume_observer_id
    writer.write((json.dumps(hello) + "\n").encode())
    await writer.drain()
    line = await asyncio.wait_for(reader.readline(), timeout=_HANDSHAKE_TIMEOUT_S)
    if not line:
        # EOF —— **不是拒绝**，是这根连接死了。上一代退场时它 backlog 里那些
        # 从没被 accept 过的连接就是这样被内核 reset 的（2026-09-15 node20）。
        # 拒绝要说出口才算数；没人说话的，换一根连接再问一次。
        raise ConnectionResetError(
            f"the control connection at {address} closed before answering the handshake"
        )
    try:
        answer = json.loads(line)
    except (ValueError, TypeError):
        answer = {}
    if not isinstance(answer, dict) or answer.get("type") != "hello_ok":
        writer.close()
        with suppress(Exception):
            await writer.wait_closed()
        if isinstance(answer, dict) and answer.get("reason") == "observer_replaced":
            raise HarnessSessionStaleError(
                "A newer observer now owns the worker connection",
                details={"worker_alive": True, "observer_replaced": True, "safe_to_resubmit": False},
            )
        raise _ControlHandshakeRejected(
            f"Harness worker at {address} refused our identity "
            f"(spawn token {spawn_token[:8] or '<none>'}…): "
            f"{str((answer.get('reason') if isinstance(answer, dict) else '') or line[:200])}"
        )
    return str(answer.get("observer_id") or "")


async def _connect_control_address(
    address: str,
    *,
    spawn_token: str = "",
    timeout_seconds: float = 5.0,
    still_starting: Callable[[], bool] | None = None,
    handshake: bool = True,
    resume_observer_id: str = "",
) -> _SocketChannel:
    """连上 worker 的命令面（unix socket 或 tcp 环回），等它绑好，**并核对它是谁**。

    地址带 scheme：裸路径 / `unix:` → AF_UNIX；`tcp:host:port` → TCP 环回。两种传输
    一份判据：连上先发一行 `{"op":"hello","spawn_token":…}` 并**等回执**
    （`_say_hello`）。

    这一道握手同时回答两个问题：worker 认不认我们（环回上任何本机进程都连得过来），
    以及**我们连到的是不是我们要的那一代**。后一问不是多余的 —— 命令面地址由
    (project, session) 算出来，每一代 worker 都绑同一个路径：上一代留下的死文件、
    上一代还没退干净的监听、它 backlog 里那条没人 accept 的连接，连"成功"都一样。
    路径不是身份，token 才是（2026-09-15 node20 session 822ee77f）。

    `handshake=False` 只给接回（`reattach_session`）里**换代之前的 worker**：它不认识
    hello 那一行，塞进去等于往命令流里注入一条它读不懂的请求。那条路的身份判据是注册表
    行 + 活动文件（worker 自己写的 pid / spawn_token）。

    spawn 之后 worker 要跑到 bind 才连得上 —— 这里必须等，但**有界**：等不到就是这个
    worker 起不来，如实报错，别让一个永远连不上的会话把请求挂死。`still_starting`
    返回 False = 进程已退出，别再等一个死人（它会把子进程 stderr 里真正有用的报错挤掉）。
    连上了但对面在窗口内一声不吭（上一代的 backlog 正是这个样子）→ 关掉重连，直到超时。
    """
    transport, endpoint = _addressing().parse_control_address(address)
    is_tcp = transport == _addressing().TRANSPORT_TCP
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    last: Exception | None = None
    while loop.time() < deadline:
        writer: asyncio.StreamWriter | None = None
        try:
            if is_tcp:
                host, port = endpoint
                reader, writer = await asyncio.open_connection(
                    host, port, limit=PROTOCOL_LINE_LIMIT_BYTES
                )
            else:
                reader, writer = await asyncio.open_unix_connection(
                    str(endpoint), limit=PROTOCOL_LINE_LIMIT_BYTES
                )
            channel = _SocketChannel(reader, writer)
            if handshake:
                channel.observer_id = await _say_hello(
                    reader, writer, spawn_token=spawn_token, address=address,
                    resume_observer_id=resume_observer_id,
                )
            return channel
        except _ControlHandshakeRejected:
            # 连上了，但那头说"你不是 spawn 我的那个后端"。这不是"还没起来"，
            # 重试一万次都一样 —— 立刻抛，别把一次身份不符熬成 5 秒超时。
            raise
        except (FileNotFoundError, ConnectionRefusedError, OSError, TimeoutError) as exc:
            # 这里面包含"连上了但没人答"（`TimeoutError`）：上一代已经死在
            # `exit_mm` 里、accept 线程不在了，可监听 socket 要到 `exit_files`
            # 才关，内核照收我们的连接。断开重连，直到我们 spawn 的那个绑上来 ——
            # **每次都要把这根连接关掉**，否则一轮 5 秒会在它 backlog 里堆上百条。
            last = exc
            if writer is not None:
                with suppress(Exception):
                    writer.close()
        if still_starting is not None and not still_starting():
            break
        await asyncio.sleep(0.05)
    raise HarnessSessionError(
        f"Harness worker never exposed its control address at {address}: {last}",
        code="harness_worker_unreachable",
    )


class _ProjectHarnessSession:
    def __init__(
        self,
        *,
        project_id: str,
        session_id: str,
        owner_user_id: str,
        platform_context_hash: str | None,
        model_binding_scope: str = "worker",
        process: asyncio.subprocess.Process | None,
        stderr_task: asyncio.Task[str] | None,
        provider_secrets: Sequence[str],
        spawn_token: str = "",
        channel: _WorkerChannel | None = None,
        worker: _WorkerHandle | None = None,
    ) -> None:
        self.project_id = project_id
        self.session_id = session_id
        self.owner_user_id = owner_user_id
        self.platform_context_hash = platform_context_hash
        self.model_binding_scope = model_binding_scope
        self.process = process
        self.stderr_task = stderr_task
        #: 子进程 stderr 的尾巴，`_kill` 收摊时定格 —— 起不来的 worker 临终说了什么，
        #: 由 spawn 它的那一方记进日志（`_new_session`）。
        self.stderr_tail = ""
        #: 中途死掉的 worker 的退出原因记进日志没有 —— 每次再问都会再算一遍，只记一次。
        self._exit_reason_logged = False
        # **全部**角色的凭据，不只是主模型那一把。单个字符串的时候，审图
        # key 出现在 stderr 里是照原样打出来的 —— 与 worker 侧那张擦除名单
        # 漏掉它是同一类缺陷：把"哪些是密钥"写成一个固定数量的东西。
        # 一条规则（`shared.lib.secret_values`，#1228）：太短的值不按原值抹。
        self._provider_secrets = harness_module("shared.lib.secret_values").secret_values(provider_secrets)
        #: 这次 spawn 的身份凭证（worker 会写进注册表）。P0-4 的 reattach
        #: 握手认它 —— pid 会复用、命令行会撞车，token 不会。
        self.spawn_token = spawn_token
        #: 与 worker 的收发面。socket = 后端可以死而复生；pipe = 老路。
        self.channel: _WorkerChannel = channel or _PipeChannel(process)
        #: worker 进程句柄。spawn 的有 asyncio 句柄，接回来的只有 pid。
        self.worker: _WorkerHandle = worker or _SpawnedWorker(process)
        self.resources = ResourceWatch()
        self._operation_lock = asyncio.Lock()
        #: 多路复用（RFC D3 / P1-1）：**一个**读者把 worker 的每一行按
        #: request_id 分发给等它的那位。从前每次 RPC 自己读，于是同一时刻
        #: 只能有一个请求在飞 —— 管理面（status/stop/interject）因此永远排在
        #: 一轮几小时的对话后面，三个补偿机制都是为这件事存在的。
        self._reader: asyncio.Task | None = None
        self._pending: dict[str, asyncio.Queue] = {}
        self._ingest_errors: dict[str, dict] = {}
        #: worker 起来时每项持久化前提成立与否 + 降级的事实（ready 的 capabilities / warnings）。
        #: None = 还没 init 或老 worker 没报。
        self.start_report: dict[str, Any] | None = None
        #: worker 退到私有临时目录跑时它报的 runtime 根（只认系统临时目录下的）；None = 在会话的正常位置。
        #: 转录摄取与结果核对按它放行（`harness_transcript_ingest._approved_runtime_root`）。
        self.private_runtime_root: Path | None = None
        #: 当前会话面 RPC 的观众。worker 的事件是**会话级**的（transcript、
        #: token 流都不带请求归属），所以它们全部交给这一位 —— 管理面的回执
        #: 只走 `_pending` 那条路，不进摄取。
        self._conversation_sink: tuple[ProtocolCallback, ProtocolCallback] | None = None
        self._conversation_request_id: str = ""
        self._journal_cursor: dict | None = None
        self.recording_since: float | None = None
        self.pending_write_since: float | None = None
        #: 接回来时 worker 正在跑的那次 RPC 的 request_id（activity.turn_id）。
        #: 空 = 接回时它闲着。非空 = 有一轮在飞而**本进程没有发起它**：它的事件
        #: 与终止 result 会从 socket 送来，得有人按这个 id 接（`rejoin`）。
        self.inflight_request_id: str = ""
        self.binding: AppRunBinding | None = None
        #: 放手时 worker 有没有回执（`_WorkerChannel.let_go`）。None = 没放过手，
        #: 或者这条传输没有回执可等（老 stdio）。
        self.release_acknowledged: bool | None = None
        self.paused = False
        self.pause_id: str | None = None
        #: 这次呈递的身份（`core.decision_offer.Offer.offer_id`）。与 pause_id
        #: 一起只从运行时的结果 / 自报里来，平台不自己编。
        self.offer_id: str | None = None
        self.expired_offer_ids: tuple[str, ...] = ()
        self.closed = False
        #: 这个会话当下预授权的高危类别。真相源是库里的
        #: `project_configs.autonomous_authorized_risk_classes`，每次派发前由
        #: `_authorize` 从那次配置读取里刷新，`_rpc_locked` 挂在每一条请求上。
        self.authorized_risk_classes: list[str] = []
        #: 显式档位，随每条请求送到 worker。
        self.autonomy_mode: str = "assisted"
        self.supports_review_pending = False
        self.legacy_approval_worker = False
        self.legacy_research_worker = False
        self.supports_science_goal = False
        self.supports_mount_identity = False
        self.supports_idle_retirement = False
        self._last_use = time.monotonic()
        self._idle_retirement: asyncio.Task | None = None
        self._idle_exit_unconfirmed = False
        self.science_goal: dict | None = None
        #: 模型命令在哪里跑（`project_configs.execution_target`），随每条请求送到 worker。
        self.execution_target: str = "local"
        self.resource_budget: dict | None = None
        #: 结构化项目最终交付目标（#1528），随每条请求送到 worker。
        self.deliverable_target: dict | None = None

    def apply_science_goal(self, goal: dict | None) -> None:
        """Accept newer session controls. Intake and resumption are single-use turn flags."""
        if not goal:
            return
        if not self.supports_science_goal or self.private_runtime_root is not None:
            if goal["enabled"]:
                raise HarnessSessionError(
                    "Restart the worker with persistent scientific goal support",
                    code="science_goal_worker_required",
                )
            return
        if self.science_goal and self.science_goal["revision"] > goal["revision"]:
            return
        self.science_goal = {**goal, "resume": False, "allow_intake": False}
        self.science_goal.pop("continue_previous", None)

    def _authorize(self, autonomy: object | None) -> None:
        """把这次派发读到的授权范围记在会话上。

        单向刷新：`autonomy` 为 None（生命周期类操作，如 terminate）时保持
        原样，不把授权悄悄清掉 —— 收回授权的正规路径是 reset（换届）。
        """
        if autonomy is None:
            return
        self.authorized_risk_classes = list(
            getattr(autonomy, "authorized_risk_classes", ()) or ()
        )
        self.autonomy_mode = str(getattr(autonomy, "mode", "") or "assisted")
        if (
            self.autonomy_mode in AUTOMATIC_MODES and self.legacy_approval_worker
        ) or (self.autonomy_mode == "continuous_research" and self.legacy_research_worker):
            # The old worker rejects the whole scope update on an unknown mode,
            # leaving even revoked grants in effect. Send the new, frozen scope
            # under its conservative policy until this worker is restarted.
            # Its old autonomous tier could also accept a recommendation alone.
            self.autonomy_mode = "assisted"
            logger.warning(
                "Session %s needs a worker restart to enable automatic decisions. "
                "Using assisted decisions with the current explicit grants.",
                self.session_id,
            )
        self.execution_target = str(getattr(autonomy, "execution_target", "") or "local")
        budget = getattr(autonomy, "resource_budget", None)
        self.resource_budget = dict(budget) if budget else None
        dt = getattr(autonomy, "deliverable_target", None)
        self.deliverable_target = dict(dt) if isinstance(dt, dict) else None

    @property
    def alive(self) -> bool:
        return not self.closed and self.worker.alive

    @property
    def observing_turn(self) -> bool:
        return bool(self._conversation_request_id and self.channel.usable)

    @property
    def conversation_in_flight(self) -> bool:
        """**本后端进程**有没有一次会话面 RPC 在飞 —— 从锁推导，不是一个布尔。

        ## 名字只回答一个问题（RFC D10 删除清单，2026-08-23）

        它原来叫 `busy`，而"忙"被拿去回答过三件事：谁拥有这个工作区、有没有
        计算在飞、这句话能不能送达。一个名字答三个问题，就是 8-21 那次事故的
        形状（两个真相源方向相反地各错一边，而分叉时没有任何一层报错）。

        现在三件事各有各的名字：所有权 = flock；活动 = worker 自报
        （`core.worker_activity`，跨进程、带心跳租约）；可寻址 = 恒真，不需要
        任何判据。**本属性只答第三种之外的那一小块**：这个后端进程手里有没有
        一次会话面 RPC 在飞。它答不了"worker 在不在算"（接回来的会话锁是空的
        而 worker 正跑着），那个问题问 `manager.is_occupied()`。

        它**永远不作为拒收理由**。占用是排队的理由，不是把话弹回去的理由。

        ## 为什么不能是标志位（wangd 2026-08-18 实测事故）

        原来 `busy` 是内存里的 bool：`_get_or_create` 置 True，`turn()` 的
        finally 清 False。它的正确性靠"每条路径都记得清"来维持，而那是维持
        不住的 —— 实测一次：worker 既没回 result 也没报错就回去等下一条请求，
        后端永远堵在读它 stdout 上（turn 的 RPC 故意没有超时：一次科研轮次
        可以跑几小时，把墙钟当取消理由是错的）。平台随后把那条 run 判成
        stale，`busy` 却还挂着 —— 这个会话被锁死到重启后端为止，用户每发一句
        「继续吧」都撞 "session is busy"。

        锁不会有这个问题：它由 `async with` 持有，return / raise / 取消
        都必然释放。让声明**就是**那把锁，"忘了清"这类 bug 从此不存在。

        窗口期（拿到 session 到进入 turn 之间）由 `claim()` 关掉：占用在
        注册表锁里一次性取得，由同一个 `finally` 释放。
        """
        return self._operation_lock.locked()

    @asynccontextmanager
    async def claim(self):
        """占住这个会话做一次操作 —— 取得和释放在同一个 with 里。"""
        await self._operation_lock.acquire()
        try:
            yield self
        finally:
            self._last_use = time.monotonic()
            self._operation_lock.release()

    def _idle_candidate(self, cutoff: float) -> bool:
        return (
            getattr(self, "supports_idle_retirement", False) and self._last_use <= cutoff
            and self._idle_retirement is None and not self.conversation_in_flight
            and not self._pending and not self._conversation_request_id
            and not self.inflight_request_id and not self.paused and not self.pause_id
            and self.binding is None and self.private_runtime_root is None
            and bool(self.spawn_token) and self.channel.usable and self.alive
        )

    async def _retire_idle(self) -> bool:
        # Never use terminate() here. Explicit termination is allowed to stop
        # work and force-kill on timeout. Idle collection has neither privilege.
        self._idle_exit_unconfirmed = True
        reply = await self._rpc_locked(
            {"op": "retire_idle", "request_id": f"idle-{uuid4().hex}"},
            terminal_types={"retained", "terminated"},
            on_progress=_noop_callback, on_protocol_event=_noop_callback,
            timeout_seconds=10, conversation=False, include_binding=False,
        )
        if reply.get("type") != "terminated":
            self._idle_exit_unconfirmed = False
            logger.info("Worker %s retained (%s)", self.session_id, reply.get("reason"))
            return False
        # Wait for the old socket and single-writer lock to disappear before
        # another turn can start a replacement at the same address.
        if not await self.worker.wait_exit(_GRACEFUL_EXIT_WAIT_S):
            logger.warning("Idle worker %s has not exited yet", self.session_id)
            return False
        self._idle_exit_unconfirmed = False
        self.closed = True
        self.channel.close()
        self.worker.release()
        await self._cancel(self._reader)
        await self._cancel(self.stderr_task)
        self._provider_secrets = []
        return True

    def _redact(self, text: str) -> str:
        """把**任何一个**角色凭据从要交给人看的文本里抹掉。

        遍历而不是取一个：新增角色自动被覆盖，不靠"记得再加一句 replace"。
        """
        return harness_module("shared.lib.secret_values").redact_values(text, self._provider_secrets)

    async def _emit_progress(self, event: dict, callback: ProtocolCallback) -> None:
        progress = protocol_user_progress(event)
        if progress is not None:
            await callback(progress)

    #: 通道先于回答断掉时，等子进程退出码的上限。退出码是诊断的一部分（它带着
    #: stderr），但一个还活着的进程可以很久不退出 —— 2026-09-15 node20：连接连进了
    #: 上一代 worker 的 backlog、随即被 reset，这里 `process.wait()` 等了 60 秒才等到
    #: **新** worker 因"没人连"自行收摊，报出来的是"进程退出了（exit 0）"：时间和原因
    #: 都指错。通道断了就说通道断了；进程还活着就说它还活着（随后 `_kill` 收掉）。
    _EXIT_CODE_WAIT_S = 5.0

    async def _process_exit_error(self) -> HarnessSessionProcessError:
        """Say why the reply never came: the child exited (with its stderr), or the
        control connection died while the child is still alive."""
        try:
            exit_code = await asyncio.wait_for(
                self.process.wait(), timeout=self._EXIT_CODE_WAIT_S
            )
        except TimeoutError:
            error = HarnessSessionProcessError(
                f"Harness worker (pid {self.process.pid}) is still running, but its "
                "control connection closed before it replied",
                exit_code=None,
                code="harness_worker_unreachable",
            )
            error.details = {"worker_alive": True, "safe_to_resubmit": False}
            return error
        stderr = self._redact(await self.stderr_task).strip()
        message = f"Harness runtime process exited before replying (exit code {exit_code})"
        if stderr:
            message = f"{message}: {stderr[-2000:]}"
        if not self._exit_reason_logged:
            # 这条原因从前只拼进那一轮的失败信息里，后端日志里一个字都没有 ——
            # 起不来的 worker 有人记（`_new_session`），跑到一半死掉的没人记。
            # 带上会话 id：诊断包和人按会话找日志，找的就是这个。
            self._exit_reason_logged = True
            logger.error(
                "Harness worker for %s/%s exited mid-session (exit code %s); "
                "worker stderr tail: %s",
                self.project_id, self.session_id, exit_code, stderr[-2000:] or "<empty>",
            )
        return HarnessSessionProcessError(message, exit_code=exit_code)

    # ── 多路复用的读者（RFC D3 / P1-1）──────────────────────────────────────
    #
    # 从前每次 RPC 自己读 worker 的输出，读到自己的终止事件为止。那意味着
    # **同一时刻只能有一个请求在飞**：一轮跑几小时，期间 status 问不到、
    # stop 送不进、插话只能绕道文件收件箱。今天的三个补偿机制都是为这一件
    # 事存在的（收件箱、待命轮、按 request_id 丢弃不匹配事件）。
    #
    # 现在一个会话一个读者，按 request_id 分发。turn 仍然单飞（`_operation_lock`）
    # —— 那是产品语义（一个 session 一条对话），不是这层的限制。

    _EOF = object()
    _QUIET_CHECK_SECONDS = 60.0

    def _ensure_reader(self) -> None:
        if self._reader is None or self._reader.done():
            self._reader = asyncio.create_task(self._read_forever())

    @contextmanager
    def _recording_activity(self):
        if self.recording_since is not None:
            yield
            return
        self.recording_since = time.monotonic()
        warning = asyncio.get_running_loop().call_later(
            10, logger.warning, "Worker history still syncing after 10s (session=%s request=%s)",
            self.session_id, self._conversation_request_id,
        )
        try:
            yield
        finally:
            warning.cancel()
            self.recording_since = None

    async def _observe_conversation_event(self, event: dict) -> None:
        sink = self._conversation_sink
        if sink is None:
            return
        on_progress, on_protocol_event = sink
        request_id = str(self._conversation_request_id or event.get("request_id") or "")
        try:
            if event.get("type") == "transcript":
                with self._recording_activity():
                    await on_protocol_event(event)
            else:
                await on_protocol_event(event)
            await self._emit_progress(event, on_progress)
        except Exception as exc:
            # The worker still owns the result. Preserve the first recording
            # failure and report it once its real terminal reply arrives.
            self._ingest_errors.setdefault(request_id, {
                "cause": self._redact(f"{type(exc).__name__}: {exc}"),
                "event_id": event.get("event_id"),
                "source_run_id": event.get("source_run_id"),
                "byte_start": event.get("byte_start"),
                "byte_end": event.get("byte_end"),
            })
            logger.exception(
                "Harness record ingestion for %s/%s failed; control reader remains available",
                self.project_id, self.session_id,
            )

    async def _read_forever(self) -> None:
        """Route control replies and live output while the conversation records its facts."""
        try:
            while True:
                line = await self.channel.read_line()
                if not line:
                    break
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    # 一行坏的不该把整条通道带走：它是转发面的损坏，事实面
                    # （events.jsonl）里那一条是好的，恢复时补得回来。
                    logger.warning("Harness session emitted invalid JSONL; skipping one line")
                    continue
                if not isinstance(event, dict):
                    continue
                request_id = str(event.get("request_id") or "")
                if (request_id and request_id == self._conversation_request_id and self.binding
                        and event.get("type") == "progress"
                        and isinstance(event.get("experiment_notice_until"), (int, float))):
                    self.resources.before_experiment(
                        self.binding.run_id, event["experiment_notice_until"]
                    )
                if self._conversation_sink is not None and request_id not in self._management_ids():
                    # A previous RPC may drain after the next reader registers. Never
                    # send its transcript to the new run's writer, even transiently.
                    if request_id and request_id != self._conversation_request_id:
                        continue
                    if event.get("type") == "token_delta":
                        await self._observe_conversation_event(event)
                    else:
                        # Preserve the order of conversation records through
                        # settlement. Live token chunks and management replies
                        # can keep flowing while the consumer waits for SQLite.
                        self._pending[self._conversation_request_id].put_nowait(event)
                    continue
                queue = self._pending.get(request_id)
                if queue is not None:
                    queue.put_nowait(event)
        except Exception:
            # 读者自己炸了（多半是 on_protocol_event 里的摄取抛了）和「worker 把连接关了」在等待方
            # 眼里长得一模一样：都是 EOF → 「控制连接在它回话之前关了」。前者此前**一个字不留**
            # （task 的异常没人 await）。2026-10-17 PC 上一轮 worker 明明把 result 写进了 events.jsonl，
            # 后端却报 harness_worker_unreachable —— 查了一小时才想到读者可能先死了。吵，然后再 EOF。
            logger.exception(
                "Harness session reader for %s/%s crashed; every pending RPC will now see EOF",
                self.project_id, self.session_id,
            )
            raise
        finally:
            # 通道没了：把还在等的全部叫醒，别让它们等一个不会来的回答。
            for queue in list(self._pending.values()):
                queue.put_nowait(self._EOF)

    def _management_ids(self) -> set[str]:
        """此刻在飞的**管理面**请求 id。它们的回执不进摄取。"""
        conversation = self._conversation_request_id
        return {rid for rid in self._pending if rid != conversation}

    async def _closed_control_error(self) -> HarnessSessionError:
        if self.process is not None and self.stderr_task is not None:
            with suppress(Exception):
                return await self._process_exit_error()
        return HarnessSessionStaleError("The project Harness control connection is unavailable")

    async def _rpc_locked(
        self,
        payload: dict,
        *,
        terminal_types: set[str],
        on_progress: ProtocolCallback,
        on_protocol_event: ProtocolCallback,
        timeout_seconds: float | None,
        conversation: bool = True,
        include_binding: bool = True,
    ) -> dict:
        if getattr(self, "supports_idle_retirement", False):
            if self._idle_retirement is not None and payload.get("op") != "retire_idle":
                raise HarnessSessionStaleError("The idle worker is closing")
            if self._idle_exit_unconfirmed and payload.get("op") not in {"retire_idle", "status"}:
                raise HarnessSessionStaleError("Idle exit has not been reconciled")
        new_turn = conversation and payload.get("op") in {"turn", "run_unattended"}
        replaced = None
        if (new_turn and self.alive and getattr(self.channel, "observer_id", "")
                and not self.channel.usable):
            # Resume only this observer, never take over a newer server's
            # connection. There is still exactly one send below.
            try:
                await self._repair_channel()
            except HarnessSessionStaleError as exc:
                replaced = exc
        if not self.alive or not getattr(self.channel, "usable", False):
            error = replaced or await self._closed_control_error()
            # This is the only boundary where we know no write was attempted.
            # A send error or a lost reply may follow a successful delivery.
            research_resume = (payload.get("system_continuation")
                               and payload.get("op") == "run_unattended"
                               and self.autonomy_mode == "continuous_research")
            if ((error.details.get("worker_alive") or self.alive) and new_turn
                    and (not payload.get("system_continuation") or research_resume)
                    and str(payload.get("message") or "").strip()):
                raise HarnessSessionError(
                    "The control connection closed before this message could be sent",
                    code="harness_message_not_sent",
                    details={**error.details, "request_dispatched": False},
                ) from error
            raise error
        request_id = str(payload["request_id"])
        # 授权范围与派活方绑定是**会话属性**，不是某个 op 的参数 —— 所以在唯一
        # 的收发口上挂，而不是让每个 op 各自记得带。
        #
        # 2026-08-13 实测的死循环：只有 `run_unattended` 带授权字段，`answer`
        # 不带。于是一个空授权起跑的 run 停在高危点上，事后把项目改成「连续」
        # 再答复也没用 —— worker 手里仍是出发时那份空的。逐个 op 补字段是
        # "护栏写成名单"：明天加第四个 op，它默认又漏。
        payload = {
            **payload,
            "authorized_risk_classes": list(self.authorized_risk_classes),
            "autonomy_mode": self.autonomy_mode,
            **({"science_goal": payload.get("science_goal") or self.science_goal}
               if self.science_goal else {}),
            "execution_target": self.execution_target,
            **({"resource_budget": dict(self.resource_budget)} if self.resource_budget else {}),
            **({"deliverable_target": dict(self.deliverable_target)} if self.deliverable_target else {}),
        }
        if include_binding and self.binding is not None:
            # worker 把它写进自己的活动文件 —— 那是**后端重启后**重建"这条 run
            # 还有主"的唯一依据。绑定原来只活在这个进程的内存里，进程一换就没了，
            # 于是刚接回来的 worker 会被启动对账当成无主进程杀掉。
            payload["app_binding"] = {
                "user_id": self.binding.user_id,
                "conversation_id": self.binding.conversation_id,
                "run_id": self.binding.run_id,
                "session_id": self.binding.session_id,
                "sandbox_attempt_id": self.binding.sandbox_attempt_id,
                "sandbox_manifest": self.binding.sandbox_manifest,
                "sandbox_manifest_hash": self.binding.sandbox_manifest_hash,
                **({"research_context": self.binding.research_context} if self.binding.research_context else {}),
                **({"network_review": self.binding.network_review}
                   if self.binding.network_review else {}),
                **({"research_deadline": self.binding.research_deadline} if self.binding.research_deadline else {}),
            }

        async with self._awaiting(
            request_id, on_progress, on_protocol_event, conversation=conversation
        ) as queue:
            if conversation and getattr(self, "spawn_token", ""):
                # A newly dispatched RPC cannot own any bytes already on disk.
                from app.services.session_event_log import journal_cursor, registry_row

                lock = _session_lock_path(self.project_id, self.session_id)
                row = registry_row(lock) if lock else {}
                if row.get("spawn_token") == self.spawn_token and row.get("events_path"):
                    path = Path(row["events_path"])
                    with suppress(OSError):
                        self._journal_cursor = journal_cursor(path, request_id, path.stat().st_size)
            try:
                await self.channel.send_line(json.dumps(payload, ensure_ascii=False) + "\n")
            except ConnectionError as exc:
                # A process can exit between the liveness check and the write.
                # Classify that same physical failure once; never replay the RPC.
                raise await self._closed_control_error() from exc
            try:
                return await self._await_terminal(
                    queue, terminal_types=terminal_types, timeout_seconds=timeout_seconds
                )
            except HarnessSessionError as exc:
                # The request was written. Preserve its identity for collection
                # in this server, exactly as adoption would in a fresh server.
                if (conversation and timeout_seconds is None and self.alive
                        and exc.details.get("worker_alive") and not exc.details.get("observer_replaced")):
                    self.inflight_request_id = request_id
                raise

    @asynccontextmanager
    async def _awaiting(
        self,
        request_id: str,
        on_progress: ProtocolCallback,
        on_protocol_event: ProtocolCallback,
        *,
        conversation: bool,
    ):
        """登记"我在等 `request_id` 的回答"：队列 + （会话面）观众，退出时一并摘掉。

        发起 RPC（`_rpc_locked`）和接回在飞那一轮（`rejoin`）共用这一份登记 ——
        两者的差别只在"这条请求是不是本进程发出去的"，而读者按 request_id 分发
        这件事对两者是同一件事。抄两份就会各自演化（一份忘了摘 sink），而分叉
        时没有任何一层报错。
        """
        queue: asyncio.Queue = asyncio.Queue()
        self._pending[request_id] = queue
        if conversation:
            self._conversation_request_id = request_id
            self._journal_cursor = None
            self._conversation_sink = (on_progress, on_protocol_event)
        self._ensure_reader()
        try:
            yield queue
        finally:
            self._last_use = time.monotonic()
            self._pending.pop(request_id, None)
            self._ingest_errors.pop(request_id, None)
            if conversation and self._conversation_request_id == request_id:
                self._conversation_sink = None
                self._conversation_request_id = ""

    async def _await_terminal(
        self,
        queue: asyncio.Queue,
        *,
        terminal_types: set[str],
        timeout_seconds: float | None,
    ) -> dict:
        conversation_id = self._conversation_request_id
        conversation = self._pending.get(conversation_id) is queue

        async def read_terminal() -> dict:
            reconnects = 0
            # A control socket can stay open after losing one line. Unlike a
            # turn deadline, silence only triggers a read of the original RPC.
            poll = (conversation and timeout_seconds is None and self.spawn_token
                    and (self.autonomy_mode == "continuous_research"
                         or conversation_id.startswith("unattended-")))
            loop = asyncio.get_running_loop()
            check_at = loop.time() + self._QUIET_CHECK_SECONDS
            cursor = 0
            while True:
                if poll and loop.time() >= check_at:
                    try:
                        cursor = await self._check_quiet_conversation(
                            queue, conversation_id, cursor,
                        )
                    except OSError:
                        logger.warning("Cannot check the durable receipt of %s", conversation_id,
                                       exc_info=True)
                    if queue.empty() and not self.alive:
                        queue.put_nowait(self._EOF)
                    check_at = loop.time() + self._QUIET_CHECK_SECONDS
                if poll and queue.empty():
                    try:
                        async with asyncio.timeout_at(check_at):
                            event = await queue.get()
                    except TimeoutError:
                        continue
                else:
                    event = await queue.get()
                if event is self._EOF:
                    if conversation and timeout_seconds is None and self.alive and reconnects < 3:
                        reconnects += 1
                        if await self._reconnect_conversation(queue):
                            continue
                    # 通道没了。是我们 spawn 的、句柄还在手上 → 报它**为什么**退出；
                    # 接回来的（只有 pid、没有句柄）→ 如实说连接丢了。此前这里对
                    # 后者会去 `self.process.wait()` 一个 None，rejoin 死在
                    # AttributeError 上而不是一句干净的 stale（#785）。
                    if self.process is None or self.stderr_task is None:
                        raise HarnessSessionStaleError(
                            "The Harness worker connection was lost before it replied",
                            details={"worker_alive": self.worker.alive,
                                     "safe_to_resubmit": False},
                        )
                    raise await self._process_exit_error()
                if conversation:
                    await self._observe_conversation_event(event)
                    if str(event.get("request_id") or "") != conversation_id:
                        continue
                if event.get("type") == "error":
                    # An explicit error for this RPC is a terminal, including
                    # when recovered after a gap. The worker may remain alive.
                    if conversation and self.inflight_request_id == conversation_id:
                        self.inflight_request_id = ""
                    message = event.get("message") or event.get("error") or "Harness RPC failed"
                    # Carry the runtime's declared identity across, not just
                    # its prose. Dropping `code` here collapsed every distinct
                    # RequestError (`pause_pending`, `invalid_request`, …) into
                    # one untyped failure, and the only thing left to classify
                    # on was an English sentence.
                    details = event.get("details")
                    raise HarnessSessionError(
                        self._redact(str(message)),
                        code=str(event.get("code") or ""),
                        error_type=str(event.get("error_type") or ""),
                        details=details if isinstance(details, dict) else None,
                        cause=self._redact(str(event.get("cause") or "")),
                    )
                if event.get("type") in terminal_types:
                    failure = self._ingest_errors.get(str(event.get("request_id") or ""))
                    if failure:
                        data = event.get("data")
                        if (conversation and event.get("type") == "result"
                                and isinstance(data, dict) and data.get("status") == "cancelled"):
                            return {**event, "data": {**data, "_transcript_incomplete": True}}
                        raise HarnessSessionError(
                            "The worker replied, but a transcript record could not be ingested. "
                            "Inspect this session's existing execution before retrying; the control "
                            "connection remains available and no task termination is inferred.",
                            code="harness_transcript_ingest_failed",
                            error_type="TranscriptIngestError",
                            cause=failure["cause"],
                            details={**failure, "control_connected": True, "safe_to_resubmit": False},
                        )
                    return event

        if timeout_seconds is None:
            # A scientific turn can legitimately run for hours or days.  Its
            # lifetime belongs to the durable Run and must only end through a
            # terminal Harness result, an explicit user cancellation, process
            # failure, or App Server shutdown.  In particular, never turn a
            # wall-clock/RPC deadline into an implicit Run cancellation.
            return await read_terminal()
        try:
            return await asyncio.wait_for(read_terminal(), timeout=timeout_seconds)
        except TimeoutError as exc:
            # A control acknowledgement owns this waiter, not the scientific
            # conversation sharing its worker. Initialization/cancellation have
            # their own process owners; this timeout must not kill unrelated work.
            raise HarnessSessionError(
                "Harness control acknowledgement timed out; delivery is unconfirmed",
                code="harness_control_timeout", error_type="TimeoutError",
                details={"worker_alive": self.worker.alive, "safe_to_resubmit": False},
            ) from exc

    async def _repair_channel(self) -> dict | None:
        """Replace only the channel of this observer on this worker generation."""
        from app.services.session_event_log import registry_row

        if not self.alive:
            return None
        lock_path = _session_lock_path(self.project_id, self.session_id)
        if lock_path is None:
            return None
        row = registry_row(lock_path)
        if (row.get("pid") != (self.process.pid if self.process is not None else self.worker.pid)
                or row.get("spawn_token") != self.spawn_token or not self.spawn_token
                or not row.get("control_socket")):
            return None
        # Drain the retiring reader before registering any new waiter.
        # Otherwise its EOF can be delivered to the replacement connection.
        await self._cancel(self._reader)
        self.channel.close()
        try:
            channel = await _connect_control_address(
                str(row.get("control_socket") or ""),
                spawn_token=self.spawn_token,
                timeout_seconds=3.0,
                handshake=int(row.get("protocol_version") or 1) >= 2,
                resume_observer_id=getattr(self.channel, "observer_id", ""),
            )
        except HarnessSessionStaleError:
            # A different server performed an explicit adoption. Do not evict
            # it with a fresh hello, consume its result or stop the worker.
            await self.detach()
            raise
        except (OSError, HarnessSessionError):
            return None
        if not self.alive:
            channel.close()
            return None
        self.channel = channel
        return row

    async def _check_quiet_conversation(
        self, queue: asyncio.Queue, request_id: str, offset: int,
    ) -> int:
        """Look for a dropped terminal in this worker's journal, without resending the RPC."""
        from app.services.session_event_log import read_events, registry_row

        if self.closed or not self.binding or self._conversation_request_id != request_id:
            return offset
        lock = _session_lock_path(self.project_id, self.session_id)
        if not lock:
            return offset
        row = registry_row(lock)
        pid = self.process.pid if self.process is not None else self.worker.pid
        path = row.get("events_path")
        if (not isinstance(path, str) or not path or row.get("pid") != pid
                or row.get("spawn_token") != self.spawn_token):
            return offset
        # The activity snapshot can still say "working" after the terminal
        # was committed. Only the exact terminal in this journal can settle it.
        # Do not chase an actively growing journal indefinitely.
        journal = Path(path)
        end = (await asyncio.to_thread(journal.stat)).st_size
        if not offset or offset > end:
            from app.services.session_event_log import resume_offset

            offset = resume_offset(journal, request_id, self._journal_cursor)
        while offset < end:
            batch = await asyncio.to_thread(read_events, journal, offset=offset)
            if batch.offset <= offset:
                return batch.offset
            offset = batch.offset
            if any(
                event.get("request_id") == request_id and event.get("type") in {"result", "error"}
                for event in batch.events
            ):
                if registry_row(lock).get("spawn_token") == self.spawn_token:
                    await self._replay_conversation(queue, journal, terminal_only=True)
                return offset
        return offset

    async def _reconnect_conversation(self, queue: asyncio.Queue) -> bool:
        """Repair an in-flight RPC without ever sending its command again."""
        row = await self._repair_channel()
        if not row:
            return False
        self._ensure_reader()
        if row.get("events_path"):
            await self._replay_conversation(queue, Path(row["events_path"]))
        return True

    async def _replay_conversation(
        self, queue: asyncio.Queue, path: Path, *, terminal_only: bool = False,
    ) -> None:
        from app.services.session_event_log import (
            EVENT_BATCH_BYTES,
            journal_cursor,
            read_events,
            resume_offset,
        )

        request = self._conversation_request_id
        offset = resume_offset(path, request, self._journal_cursor)
        end = path.stat().st_size
        while offset < end:
            batch = await asyncio.to_thread(
                read_events, path, offset=offset, max_bytes=min(end - offset, EVENT_BATCH_BYTES),
            )
            if batch.offset <= offset:
                break
            offset = batch.offset
            for event in batch.events:
                if event.get("request_id") != self._conversation_request_id:
                    continue
                kind = event.get("type")
                if kind in {"result", "error"}:
                    queue.put_nowait(_materialize_event_blobs(event))
                    return
                if kind == "transcript" or (not terminal_only and kind != "token_delta"):
                    # Replay source records through the existing idempotent
                    # writer. Do not duplicate live token/progress callbacks.
                    await self._observe_conversation_event(event)

            if request not in self._ingest_errors:
                self._journal_cursor = journal_cursor(path, request, offset)

    async def _catch_up(self, queue: asyncio.Queue, replay: Callable[[], Awaitable[dict | None]]):
        """Let newly dispatched children report while older files catch up.

        A child that starts at byte zero carries its own identity and adapter
        state. Keep the root, continuations, EOF and settlement in FIFO order
        behind the gap. Only this coroutine touches the live fact writer.
        """
        from app.services.execution_ingest import child_run_identity

        children: set[str] = set()
        buffered = []
        recovery = asyncio.create_task(replay())
        receive = None
        try:
            while not recovery.done():
                receive = asyncio.create_task(queue.get())
                await asyncio.wait((receive, recovery), return_when=asyncio.FIRST_COMPLETED)
                if not receive.done():
                    await self._cancel(receive)
                    break
                event = receive.result()
                if event is self._EOF or event.get("type") in {"result", "error"}:
                    buffered.append(event)
                    break
                if event.get("type") == "progress":
                    await self._observe_conversation_event(event)
                    continue
                if (event.get("type") == "transcript"
                        and event.get("request_id") == self._conversation_request_id):
                    path = event.get("transcript_path")
                    raw = event.get("event")
                    if (isinstance(path, str) and path and event.get("byte_start") == 0
                            and isinstance(raw, dict) and child_run_identity(raw)):
                        children.add(path)
                    if isinstance(path, str) and path in children:
                        await self._observe_conversation_event(event)
                        continue
                buffered.append(event)
            result = await recovery
            # Rebuild the queue synchronously, before the reader can append.
            if buffered:
                while not queue.empty():
                    buffered.append(queue.get_nowait())
                for event in buffered:
                    queue.put_nowait(event)
            return result
        finally:
            await self._cancel(receive)
            await self._cancel(recovery)

    async def rejoin(
        self,
        *,
        request_id: str,
        on_progress: ProtocolCallback,
        on_protocol_event: ProtocolCallback,
        before_wait: Callable[[], Awaitable[dict | None]] | None = None,
    ) -> dict:
        """接回**别的后端**发出去、此刻仍在飞的那一轮（P0-4 另一半，issue #785）。

        与 `turn` / `answer` 只有一个差别：请求不由本进程发出。其余一模一样 ——
        同一份登记（队列 + 会话面观众）、同一份终止等待、同一份 pause 记账。
        worker 那头（`SocketRequestSource._adopt`）已经把转发面换到我们这根
        socket 上，所以这一轮**之后**的事件（含带同一 request_id 的终止 result）
        会实时送来；断连到重连之间那段，调用方在 `before_wait` 里按水位补
        （它在观众登记**之后**跑，于是两段之间没有缝）。

        同时只能有一个观察者，生命周期由调用方的 `claim()` 持有。
        观察者失败或取消后可以接回同一 RPC，不再维护一份永久的“曾接回”集合。
        """
        if not self.alive:
            raise HarnessSessionStaleError("The project Harness process is no longer alive")
        if not getattr(self.channel, "usable", False):
            # A previous collector may have exhausted its short socket retries.
            # Re-observing a closed channel otherwise loops forever on stale.
            if not await self._repair_channel():
                raise HarnessSessionStaleError(
                    "Cannot yet reconnect to the existing worker",
                    details={"worker_alive": self.alive, "safe_to_resubmit": False},
                )
        async with self._awaiting(
            request_id, on_progress, on_protocol_event, conversation=True
        ) as queue:
            recovered = None
            if before_wait is not None:
                with self._recording_activity():
                    recovered = await self._catch_up(queue, before_wait)
            if recovered is not None:
                queue.put_nowait(recovered)
            terminal = await self._await_terminal(queue, terminal_types={"result"}, timeout_seconds=None)
        result = terminal.get("data")
        if not isinstance(result, dict):
            raise HarnessSessionError("Harness turn result is missing data")
        await self._apply_result_pause(result)
        self.inflight_request_id = ""
        return {**result, "_session_resumable": self.paused}

    async def initialize(
        self,
        *,
        home_dir: Path,
        org_home: Path,
        projects_home: Path,
        state_dir: Path,
        workspace_dir: Path,
        platform_context_snapshot: dict | None,
        on_progress: ProtocolCallback,
        on_protocol_event: ProtocolCallback,
    ) -> None:
        async with self._operation_lock:
            payload = {
                "op": "init",
                "request_id": f"init-{uuid4().hex}",
                "tenant_id": settings.runtime_tenant_id,
                "project_id": self.project_id,
                "session_id": self.session_id,
                "home_dir": str(home_dir),
                # 这一轮读写哪个组织的知识 —— 在请求里说，不靠 worker 的环境（`_temporary_home`）。
                "org_home": str(org_home),
                # 这个项目的项目层（KB、记忆、作业账本）—— 一个项目一份，谁的会话写的都进这一份。
                "projects_home": str(projects_home),
                "state_dir": str(state_dir),
                "workspace_dir": str(workspace_dir),
                # 这个家是不是只有一个租户（装配层答，业务代码不读档位名）：是 → 家的身份
                # marker 读不到时 worker 留在这个家、坏了留底重建；不是 → 换私有临时家
                # （RFC_WORKER_START_IS_NOT_A_GATE §3.1 / §3.5）。
                "home_is_single_tenant": the_worker_home_has_one_tenant(),
            }
            if platform_context_snapshot:
                payload["platform_context"] = platform_context_snapshot
            ready = await self._rpc_locked(
                payload,
                terminal_types={"ready"},
                on_progress=on_progress,
                on_protocol_event=on_protocol_event,
                timeout_seconds=settings.harness_timeout_seconds,
            )
            self.model_binding_scope = str(ready.get("model_binding_scope") or "worker")
            self.legacy_approval_worker = ready.get("supports_review_pending") is not True
            self.legacy_research_worker = ready.get("supports_continuous_research") is not True
            self.supports_science_goal = ready.get("supports_science_goal") is True
            self.supports_mount_identity = ready.get("supports_mount_identity") is True
            self.supports_idle_retirement = ready.get("supports_idle_retirement") is True
            if int(ready.get("sandbox_protocol_version") or 0) != SANDBOX_PROTOCOL_VERSION:
                await self._kill()
                raise HarnessSessionError(
                    "Harness worker does not implement the required RunAttempt sandbox protocol"
                )
            # worker 起来了，但哪些持久化前提没成立、为什么 —— 原样留在会话上（界面与诊断包
            # 的读者在后面的窄单接）。**缺席的键读作「未报告」**：老 worker 不发这两个字段。
            capabilities = ready.get("capabilities")
            warnings = ready.get("warnings")
            report: dict[str, Any] = {
                "capabilities": dict(capabilities) if isinstance(capabilities, dict) else None,
                "warnings": list(warnings) if isinstance(warnings, list) else None,
            }
            if report["warnings"]:
                # 补事实：所有者 / 权限原文 / reparse / 自己派出的持有者 / 令牌，以及按表算的修复提案
                # （RFC §3.2）。探针跑子进程（icacls / getfacl），放到线程里。
                from app.config import the_data_root
                from app.services.environment_facts import enrich_report

                report = await asyncio.to_thread(
                    enrich_report, report, project_id=self.project_id,
                    session_id=self.session_id, data_root=the_data_root(),
                ) or report
            self.start_report = report
            self.private_runtime_root = _private_runtime_root_from(ready, report)
            for warning in self.start_report["warnings"] or []:
                if not isinstance(warning, dict):
                    continue
                logger.warning(
                    "Harness worker for %s/%s started degraded: %s (%s) at %s: %s",
                    self.project_id, self.session_id,
                    warning.get("code"), warning.get("capability"),
                    warning.get("path"), warning.get("error"),
                )

    async def turn(
        self,
        *,
        binding: AppRunBinding,
        message: str,
        on_progress: ProtocolCallback,
        on_protocol_event: ProtocolCallback,
        unattended: bool = False,
        system_continuation: bool = False,
        max_turns: int | None = None,
        background_curation: bool = False,
        science_goal: dict | None = None,
        cancelled_run_ids: tuple[str, ...] = (),
    ) -> dict:
        """一次平台操作。

        `unattended=True` 时改用 `op=run_unattended`：一次 RPC 跑到真正做完
        （或需要人）为止，续轮发生在 harness 进程**内部**。

        为什么这不是"又加一个模式"：UI 上的 Autonomous 开关本来就传到了这里，
        但它此前只接通了"自动批准"（HARNESS_AUTO_APPROVE），没有接通"接着往下
        走"——于是 autonomous 名不副实，每一轮仍要外部推一把。实测后果：这几轮
        E2E 全靠外挂脚本喂，而那个脚本按 DB 缓存态判断，误标过正在干活的 run。
        接上之后平台第一次真正拥有无人值守驱动。
        """
        # 授权范围不在这里逐个 op 拼 —— 它挂在 `_rpc_locked`，每条请求都带。
        op_payload: dict = (
            {
                "op": "run_unattended",
                "request_id": f"unattended-{binding.run_id}",
                "message": message,
                **({"max_turns": max_turns} if max_turns is not None else {}),
            }
            if unattended
            else {"op": "turn", "request_id": f"turn-{binding.run_id}", "message": message}
        )
        # 占用由调用方的 `claim()` 持有 —— 这里不再自己加锁、也没有标志要清。
        if background_curation:
            op_payload["background_curation"] = True
        if cancelled_run_ids:
            op_payload["cancelled_run_ids"] = list(cancelled_run_ids)
        if science_goal and self.science_goal:
            if self.science_goal["revision"] == science_goal["revision"]:
                op_payload["science_goal"] = science_goal
            elif science_goal.get("resume") or science_goal.get("continue_previous"):
                raise HarnessSessionStaleError(
                    "This goal revision is no longer active", code="review_superseded",
                )
        if system_continuation:
            op_payload["system_continuation"] = True
        if self.paused:
            raise HarnessSessionError("The project is waiting for an answer")
        self.binding = binding
        terminal = await self._rpc_locked(
            op_payload,
            terminal_types={"result"},
            on_progress=on_progress,
            on_protocol_event=on_protocol_event,
            timeout_seconds=None,
        )
        result = terminal.get("data")
        if not isinstance(result, dict):
            raise HarnessSessionError("Harness turn result is missing data")
        await self._apply_result_pause(result)
        return {**result, "_session_resumable": self.paused}

    async def deliver(self, *, kind: str, text: str, author: str = "user",
                      message_id: str = "", run_id: str = "") -> dict:
        """Concurrent management RPC, including a parked worker's terminal receipt."""
        op = "stop" if kind == "stop" else "interject"
        terminal = await self._rpc_locked(
            {
                "op": op,
                "run_id": run_id,
                "request_id": f"{op}-{uuid4().hex}",
                "text": text,
                "author": author,
                "message_id": message_id,
            },
            terminal_types={"accepted"},
            on_progress=_noop_callback,
            on_protocol_event=_noop_callback,
            timeout_seconds=10.0,
            conversation=False,
        )
        result = terminal.get("result")
        if isinstance(result, dict):
            await self._apply_result_pause(result)
        return {
            "delivered": True,
            "result": result if isinstance(result, dict) else None,
            "item_id": str(terminal.get("item_id") or ""),
            "occupancy": str(terminal.get("occupancy") or ""),
        }

    async def resume_completion(self, run_id: str) -> None:
        status = await _probe_worker_status(self)
        if not status or not status.get("completion_resume"):
            raise HarnessSessionError("This runtime does not support completion recovery")
        await self._rpc_locked(
            {"op": "resume_completion", "run_id": run_id,
             "request_id": f"completion-{uuid4().hex}"},
            terminal_types={"accepted"}, on_progress=_noop_callback,
            on_protocol_event=_noop_callback, timeout_seconds=10.0, conversation=False)

    async def sync_scope(self, *, include_binding: bool = True) -> list[str]:
        """把这个会话**当下**的档位推给 worker，返回它施加之后自报的档位。

        走管理面（不拿 `_operation_lock`）—— 它必须能与飞行中的一轮并发，
        因为需要它的时刻恰恰就是"一轮正跑着，人改了设置"。

        worker 侧 `sync` 自己什么都不做：档位随**每条**请求挂在必经点上，
        这条请求存在的意义就是让那个必经点被走一次（见 `_handle_management_op`）。
        """
        # Never submit an empty answer to a worker that predates review_pending.
        self.supports_review_pending = False
        terminal = await self._rpc_locked(
            {
                "op": "sync",
                "request_id": f"sync-{uuid4().hex}",
            },
            terminal_types={"accepted"},
            on_progress=_noop_callback,
            on_protocol_event=_noop_callback,
            timeout_seconds=10.0,
            conversation=False,
            include_binding=include_binding,
        )
        self.supports_review_pending = terminal.get("supports_review_pending") is True
        applied = terminal.get("authorized_risk_classes")
        return [str(item) for item in applied] if isinstance(applied, list) else []

    async def reset_conversation(self) -> dict:
        """清对话历史。只在**空闲**时可用。

        与 CLI 同一条约束：它清的是正在被使用的 messages 与 hook_state，
        跑轮中清等于把 agent 的记忆从它手里抽走。`_operation_lock` 在这里既是
        互斥也是判据 —— 拿不到就说明有活在跑，如实拒绝而不是排队等。
        """
        if self._operation_lock.locked():
            raise ResetRefused("会话正在运行，请等这次执行结束后再重置对话。",
                               en="This Session is running. Reset the conversation after this run finishes.")
        async with self._operation_lock:
            if self.paused:
                raise ResetRefused("有问题在等你回答，请先回答再重置对话。",
                                   en="A question is waiting for your answer. Answer it before resetting.")

            async def _noop(_event: dict) -> None:
                return None

            terminal = await self._rpc_locked(
                {"op": "reset", "request_id": f"reset-{uuid4().hex}"},
                terminal_types={"result"},
                on_progress=_noop,
                on_protocol_event=_noop,
                timeout_seconds=60.0,
            )
            data = terminal.get("data")
            return data if isinstance(data, dict) else {"status": "completed"}

    def pending_review(self) -> PendingReview | None:
        if (not self.supports_review_pending or not self.paused or not self.binding
                or not self.pause_id or self.autonomy_mode not in AUTOMATIC_MODES):
            return None
        return PendingReview(
            self.binding, self.pause_id, self.offer_id, self.autonomy_mode,
            tuple(self.authorized_risk_classes),
        )

    async def answer(
        self,
        *,
        binding: AppRunBinding,
        answer: str,
        choice: dict | None = None,
        text_offer_id: str | None = None,
        interface_language: str = "zh",
        review_pending: PendingReview | None = None,
        allow_continuation: bool = False,
        on_progress: ProtocolCallback,
        on_protocol_event: ProtocolCallback,
    ) -> dict:
        # 占用由调用方的 `claim()` 持有 —— 同 turn：取得和释放在一个 with 里，
        # 这里不再自己加锁，也没有标志要清。
        if review_pending is not None and (
            answer or choice is not None or text_offer_id or self.pending_review() != review_pending
        ):
            raise HarnessSessionStaleError(
                "The original pause or its approval settings have changed", code="review_superseded"
            )
        if (
            not self.paused
            or self.binding is None
            or self.binding.identity != binding.identity
            or not self.pause_id
        ):
            raise HarnessSessionStaleError(
                "No addressable live pause is bound to this user, conversation, and Run"
            )
        # Recheck after acquiring the worker claim. Its pause may have
        # changed since HTTP admission even if the same run is still alive.
        answered = text_offer_id or str((choice or {}).get("offer_id") or "").strip()
        if answered and answered != self.offer_id:
            if answered in self.expired_offer_ids:
                raise HarnessApprovalExpiredError(answered=answered, live=self.offer_id)
            raise HarnessAnswerSupersededError(answered=answered, live=self.offer_id)
        consumed = (self.pause_id, self.offer_id, self.expired_offer_ids)
        self.paused = False
        self.pause_id = None
        self.offer_id = None
        self.expired_offer_ids = ()
        try:
            terminal = await self._rpc_locked(
                {
                    "op": "answer",
                    "request_id": f"answer-{uuid4().hex}",
                    "pause_id": consumed[0],
                    "answer": answer,
                    **({"allow_continuation": True} if allow_continuation else {}),
                    "interface_language": interface_language,
                    **({"review_pending": True} if review_pending is not None else {}),
                    # 人点的那个按钮的**身份**。带上它，harness 侧判定答复是一次
                    # 集合成员检查；不带才回落到按文案解析 —— 而文案解析正是
                    # 2026-08-19 静默丢弃人工授权的那条路。
                    **({"choice": choice} if choice else {}),
                    **({"text_offer_id": text_offer_id} if text_offer_id else {}),
                },
                terminal_types={"result"},
                on_progress=on_progress,
                on_protocol_event=on_protocol_event,
                timeout_seconds=None,
            )
        except BaseException as exc:
            if getattr(exc, "details", {}).get("worker_alive"):
                # A delivered answer may already have been consumed. Only the
                # worker can re-establish the current question on recovery.
                raise
            current = (current_pause_result(getattr(exc, "details", None))
                       if getattr(exc, "code", "") == "pause_conflict" else None)
            if current is not None:
                await self._apply_result_pause(current)
                raise
            self.pause_id, self.offer_id, self.expired_offer_ids = consumed
            self.paused = True
            raise
        result = terminal.get("data")
        if not isinstance(result, dict):
            raise HarnessSessionError("Harness answer result is missing data")
        await self._apply_result_pause(result)
        return {**result, "_session_resumable": self.paused}

    async def _apply_result_pause(self, result: dict) -> None:
        """Atomically update the CAS token carried by a terminal result."""
        if result.get("status") != "paused":
            self.paused = False
            self.pause_id = None
            self.offer_id = None
            self.expired_offer_ids = ()
            self.binding = None
            return
        pause_event = result.get("pause_event")
        event_pause_id = (
            str(pause_event.get("pending_tool_call_id") or "").strip()
            if isinstance(pause_event, dict)
            else ""
        )
        result_pause_id = str(result.get("pause_id") or "").strip()
        if not event_pause_id or (result_pause_id and result_pause_id != event_pause_id):
            await self._kill()
            raise HarnessSessionStaleError(
                "Harness returned a paused result without a consistent addressable pause_id"
            )
        offer = pause_event.get(PAUSE_OFFER_KEY) if isinstance(pause_event, dict) else None
        self.offer_id = (
            str(offer["offer_id"])
            if isinstance(offer, dict) and str(offer.get("offer_id") or "").strip()
            else None
        )
        meta = pause_event.get("metadata") if isinstance(pause_event, dict) else None
        raw_expired = (
            meta.get("approval_renewed_from_offer_ids") if isinstance(meta, dict) else None
        )
        self.expired_offer_ids = (
            tuple(str(item) for item in raw_expired if str(item).strip())
            if isinstance(raw_expired, list)
            else ()
        )
        self.pause_id = event_pause_id
        self.paused = True

    async def terminate(self) -> None:
        if self._idle_retirement is not None:
            await asyncio.shield(self._idle_retirement)
        try:
            await asyncio.wait_for(self._operation_lock.acquire(), timeout=5)
        except TimeoutError:
            await self._kill()
            return
        try:
            if self.closed:
                return
            if self.alive:
                noop: ProtocolCallback = _noop_callback
                try:
                    await self._rpc_locked(
                        {"op": "terminate", "request_id": f"terminate-{uuid4().hex}"},
                        terminal_types={"terminated"},
                        on_progress=noop,
                        on_protocol_event=noop,
                        timeout_seconds=settings.harness_timeout_seconds,
                    )
                except HarnessSessionError:
                    pass
                else:
                    # 它答应退场了 —— 让它自己走完：存盘、摘转发面、**收走自己的
                    # socket 文件**。紧接着就发 SIGTERM（从前的写法）会把它杀在半路：
                    # 文件留在盘上，监听 socket 在它 `exit_files` 之前还开着；而这边
                    # 按"命令行还像不像 worker"判它已死、立刻 spawn 并连**同一个**
                    # 地址 —— 连进的是垂死那个的 backlog（2026-09-15 node20，
                    # session 822ee77f：新 worker 没人连、60 秒后自行收摊，用户那一轮
                    # 落成 "exited before replying (exit code 0)"）。
                    await self.worker.wait_exit(_GRACEFUL_EXIT_WAIT_S)
            await self._kill()
        finally:
            self._operation_lock.release()

    async def _kill(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.channel.close()          # socket 关掉 = worker 那头读到 EOF
        self.worker.signal_stop()     # 接回来的进程不是我们的子进程，得显式发信号
        if self.worker.alive and not await self.worker.wait_exit(5):
            self.worker.force_kill()
            await self.worker.wait_exit(5)
        if self.stderr_task is not None:
            self.stderr_tail = self._redact(await self.stderr_task)
        self._provider_secrets = []

    async def detach(self) -> None:
        """放手，不收摊：本**后端**退场，会话不退场（RFC 异步运行时 P0）。

        与 `terminate()` 是两件事，别用一条规则处理：
          · terminate —— 这个**会话**结束（登出、换绑定 respawn、进程已死清账）：
            发 op=terminate 让 worker 存盘退场，退不了就杀。
          · detach —— 这个**后端**结束，会话不结束：只把我们这头的收发面摘掉。
            socket 那头读到 EOF 就把转发面摘掉、只等下一个后端（事件照落
            events.jsonl；新后端按注册表接回来、按水位补齐）。它摘完会把连接
            关掉，那就是放手的回执 —— 这里等它（有界，见 `let_go`），于是本后端
            退场时，每个 worker 放没放开它是一件确认过的事（#1253）。

        ## 为什么要有这个方法（2026-09-03 node20 部署 0c9e557）

        lifespan 的收尾段一直调的是 `terminate_all()` —— 8-03 写的，那时 worker
        是 stdin 子进程，后端一死管道 EOF 它本来就跟着走，terminate 只是让它体面
        一点。P0（8-18~8-23）让 worker 自成进程组、命令面走 socket、事件落盘，
        部署脚本据此承诺"不动 worker"，而这一行没人回头看：每次部署，停靠中的
        worker 都被自己人 terminate 掉（session b4ebcffe 的 events.jsonl 最后
        一条 `terminated reason=terminate`，与 backend.log 的 Shutting down 同一
        秒）。承诺只在零停靠 worker 时成立，脚本收尾如实报红。

        不等 `_operation_lock`：在飞的 RPC 已被 `shutdown_detached_executions`
        取消；就算还有，等它跑完也不是这一步的事 —— 转发面消失既不该拖住关机，
        也不该销毁研究。老 stdio worker（`_PipeChannel`）没有可接回的命令面：
        关掉 stdin 就是 EOF，它跑完队列自己退场（P0-3），这里同样不杀。
        """
        if self._idle_retirement is not None:
            await asyncio.shield(self._idle_retirement)
        if self.closed:
            return
        self.closed = True
        # 读者先停：放手的回执（worker 关掉连接 = EOF）要由 `let_go` 亲自读到，
        # 读者还在就会把它吃掉。
        await self._cancel(self._reader)
        self._reader = None
        try:
            # socket：半关写端 → worker 读到 EOF、摘转发面 → 它关连接 = 回执（有界）。
            self.release_acknowledged = await self.channel.let_go(_RELEASE_ACK_TIMEOUT_S)
        finally:
            # 回执等没等到、等的时候出没出错，这一步都得做：它才是"孩子归操作系统"。
            self.worker.release()   # 我们这头的管道关掉；asyncio 从此不再替我们杀它
        if self.release_acknowledged is False:
            logger.warning(
                "Released %s/%s without its acknowledgement within %.1fs — "
                "the next App Server can still adopt it (letting go and taking over "
                "are mutually exclusive on the worker side), but the moment it let go "
                "was not confirmed",
                self.project_id, self.session_id, _RELEASE_ACK_TIMEOUT_S,
            )
        await self._cancel(self.stderr_task)
        self.stderr_task = None
        # 放手之后不再持有句柄：谁再问"它为什么退出"（`_process_exit_error`
        # 要 `process.wait()`）都会等一个**不会退出**的进程。没有句柄就只剩
        # 一句如实的"不在本进程手里"。
        self.process = None
        self._provider_secrets = []

    @staticmethod
    async def _cancel(task: asyncio.Task | None) -> None:
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task


async def _noop_callback(_event: dict) -> None:
    return None


class HarnessSessionManager:
    """In-memory one-process-per-Research-Session registry for the local App Server."""

    def __init__(self) -> None:
        self._sessions: dict[str, _ProjectHarnessSession] = {}
        self._registry_lock = asyncio.Lock()
        self._stale_binding_handler: (
            Callable[[AppRunBinding], Awaitable[None]] | None
        ) = None
        self._adoption_handler: Callable[[_ProjectHarnessSession], None] | None = None

    @asynccontextmanager
    async def _registry_for(self, key: str):
        # Only callers for this key wait behind a snapshot and process exit.
        # A cancelled request must not cancel a retirement already on the wire.
        while True:
            async with self._registry_lock:
                session = self._sessions.get(key)
                retiring = getattr(session, "_idle_retirement", None)
                if retiring is None and not (
                    getattr(session, "_idle_exit_unconfirmed", False) and session.alive
                ):
                    yield
                    return
            if retiring is not None:
                await asyncio.shield(retiring)
            else:
                # An acknowledgement may be lost after delivery. A status reply
                # on this same ordered channel proves retirement was declined.
                # Never dispatch a new turn into an exit still in progress.
                status = await _probe_worker_status(session)
                if status and status.get("spawn_token") == session.spawn_token:
                    session._idle_exit_unconfirmed = False
                elif session.alive:
                    raise HarnessSessionStaleError("Could not confirm idle worker state")

    async def _collect_one(self, key: str, session: _ProjectHarnessSession, cutoff: float) -> bool:
        try:
            activity = await asyncio.to_thread(
                read_worker_activity, session.project_id, session.session_id
            )
            if (activity is None or activity.state != "idle" or activity.turn_id
                    or activity.app_binding or activity.spawn_token != session.spawn_token):
                return False
            # A spawn or shutdown may hold this lock for a long time.
            # Collection is optional and can defer to the next tick.
            if self._registry_lock.locked():
                return False
            async with self._registry_lock:
                # A claim, a new control RPC or a replacement may have won
                # during disk I/O. Recheck before reserving the worker.
                if self._sessions.get(key) is not session or not session._idle_candidate(cutoff):
                    return False
                session._idle_retirement = asyncio.current_task()
            try:
                if not await session._retire_idle():
                    return False
                if self._sessions.get(key) is session:
                    self._sessions.pop(key)
                return True
            finally:
                session._idle_retirement = None
        except Exception:
            logger.warning("Could not retire idle session %s", key, exc_info=True)
            return False

    async def collect_idle_sessions(self) -> int:
        timeout = settings.harness_session_idle_seconds
        if timeout <= 0:
            return 0
        cutoff = time.monotonic() - timeout
        candidates = [
            (key, session) for key, session in self._sessions.items()
            if session._idle_candidate(cutoff)
        ]
        # Leave executor capacity for active research even on a large server.
        slots = asyncio.Semaphore(4)

        async def collect(key, session):
            async with slots:
                return await self._collect_one(key, session, cutoff)

        outcomes = await asyncio.gather(*(collect(key, session) for key, session in candidates))
        return sum(outcomes)

    async def run_idle_collector(self, stop: asyncio.Event) -> None:
        from app.services.lifecycle import is_shutting_down

        while not stop.is_set() and settings.harness_session_idle_seconds > 0:
            try:
                await asyncio.wait_for(stop.wait(), min(30, settings.harness_session_idle_seconds))
                return
            except TimeoutError:
                if stop.is_set() or is_shutting_down():
                    return
            try:
                await self.collect_idle_sessions()
            except Exception:
                logger.exception("Could not check idle sessions")

    def set_adoption_handler(
        self, handler: Callable[[_ProjectHarnessSession], None] | None
    ) -> None:
        """接回一个活 worker 之后，把它交给谁去**接上它正在跑的那一轮**（#785）。

        接回本身只恢复"它在为谁跑"（binding）；在飞那一轮的事件与终止 result
        还得有人按 request_id 去接，并在这个进程里重跑一遍收尾（run 终态 /
        pause 呈递 / 交付）。那是执行层的事（`local_execution.rejoin_adopted_session`），
        管理器不认识 DB 行，所以只留一个钩子。生产在 main.lifespan 接；不接
        不是错误，只是退化回 #784 的状态：worker 活着、那一轮的账等下次重启补。

        钩子是**同步**的、且在注册表锁里被调：它只该起一个后台任务，不许 await。
        """
        self._adoption_handler = handler

    def set_stale_binding_handler(
        self, handler: Callable[[AppRunBinding], Awaitable[None]] | None
    ) -> None:
        """respawn 送走一个停靠中的 pause 时，用它把那条 run 立刻标成可恢复。

        生产环境在 main.lifespan 接 `mark_orphaned_harness_runs` —— 与登出
        （auth.logout）同一条处理路。不接的话不是错误，只是退化：下一条消息
        会先撞一次 HarnessSessionStaleError 再由既有恢复路自愈。
        """
        self._stale_binding_handler = handler

    @staticmethod
    def _key(project_id: str, session_id: str) -> str:
        return f"{settings.runtime_tenant_id}:{project_id}:{session_id}"

    def private_runtime_root(self, project_id: str, session_id: str) -> Path | None:
        """活着的 worker 退到私有临时目录跑时报的 runtime 根；没有活 worker 或它在正常位置 → None。"""
        session = self._sessions.get(self._key(project_id, session_id))
        if session is None or not session.alive:
            return None
        return session.private_runtime_root

    def environment_report(self, project_id: str, session_id: str) -> dict[str, Any] | None:
        """活着的 worker 起来时报的能力位与降级事实（已补事实与提案）。没有活 worker → None。
        读者：会话条幅、run 摘要、诊断包（`app.services.session_environment`）。"""
        session = self._sessions.get(self._key(project_id, session_id))
        if session is None or not session.alive:
            return None
        return session.start_report

    async def _new_session(
        self,
        *,
        user: User,
        project_id: str,
        session_id: str,
        role_bindings: RoleBindings,
        platform_context_snapshot: dict | None,
        on_progress: ProtocolCallback,
        on_protocol_event: ProtocolCallback,
    ) -> _ProjectHarnessSession:
        reasoning_backend(role_bindings)
        root, home_dir, session_state, workspace_dir, python = _paths(
            user, project_id, session_id
        )
        # spawn token：这一次 spawn 的身份凭证，worker 写进注册表（session
        # 锁记录）。pid 会被复用、命令行会撞车 —— 将来 reattach（P0-4）握手
        # 认的是它，不是"看起来像我们的进程"。
        spawn_token = uuid4().hex
        child_env = _child_environment(root, role_bindings)
        from app.services.literature_access import literature_access
        child_env.update(await literature_access.environment(user))
        child_env["HARNESS_SPAWN_TOKEN"] = spawn_token
        control_address = _control_address(project_id, session_id)
        if control_address is not None:
            child_env["HARNESS_CONTROL_SOCKET"] = control_address
        process = await _spawn_child_owned_by_the_os(
            [python, "-m", "platform_runtime", "--serve"],
            cwd=str(root),
            env=child_env,
            limit=PROTOCOL_LINE_LIMIT_BYTES,
            # detach（RFC 异步运行时 P0）：worker 自成会话/进程组，后端的
            # 信号（Ctrl-C 打给前台进程组、uvicorn 关停给自己组的 SIGTERM）
            # 不再连坐正在跑几小时研究的 worker。父子关系不变 —— 本进程仍
            # 能 wait/kill 这个 handle；stdio 管道也照常（P0-2 换 socket 前
            # 协议不动）。后端死了管道 EOF，worker 存盘退出，与现状一致。
            **harness_module("shared.lib.process_control").detached_spawn_kwargs(),
        )
        # 派活落账（只存 token 的哈希）：重启后回收孤儿时靠它认亲，见 `spawn_ledger`。
        from app.services.spawn_ledger import record_spawn

        record_spawn(project_id, session_id, spawn_token, getattr(process, "pid", None))
        session = _ProjectHarnessSession(
            project_id=project_id,
            session_id=session_id,
            owner_user_id=user.id,
            platform_context_hash=_snapshot_hash(platform_context_snapshot),
            process=process,
            stderr_task=asyncio.create_task(_drain_stderr(process.stderr)),
            provider_secrets=[resolved_api_key(item) or "" for item in role_bindings.values()],
            spawn_token=spawn_token,
        )
        started = asyncio.get_running_loop().time()
        try:
            if control_address is not None:
                # 地址是**具体**的（unix 路径 / tcp 具体端口，都由后端定下来交给 worker），
                # 所以这里没有「先问出地址」这一步，直接连 —— 连上之后要过身份握手
                # （`_say_hello`）：同一个地址上一代也绑过，路径不是身份。这个 worker
                # 是本 release spawn 的，一定握手。
                #
                # **不再退回管道。** 那条回退是 D8 drain 换代期的东西（老 worker 不认
                # HARNESS_CONTROL_SOCKET、照旧读 stdin），换代早已结束；而它正是把「连不上」
                # 变成「静默死锁」的那一段 —— 后端往 stdin 写、worker 在 socket 上等，
                # 两边都不报错，会话永远停在"正在启动"（2026-08-19 node20 实测）。
                #
                # 新 worker 绑不上会**当场退出**（`control_socket_unavailable`），所以
                # 连不上就是连不上：如实报错，把 worker 的 stderr 交出去。stdio 仍然是
                # 一种**配置出来的模式**（`harness_control_socket` 关掉时 `control_address`
                # 为 None），只是不再当回退用。
                #
                # 连接失败也在这个 try 里：从前它在外面，连不上就把一个活着的 worker
                # 留在那儿攥着会话锁（直到它 60 秒后自己收摊）—— 用户马上重发一次撞的
                # 是 project_busy，而那个"别人"是我们自己刚起的。
                session.channel = await _connect_control_address(
                    control_address, spawn_token=spawn_token,
                    still_starting=lambda: process.returncode is None,
                )
            await session.initialize(
                home_dir=home_dir,
                # org 层是**这个组织**的（`config.the_org_home`）：项目的成员都在项目
                # 所在的组织里（加成员时按组织核过），所以就是说话这个人的组织。
                org_home=the_org_home(user.institution_id),
                projects_home=the_projects_home(),
                state_dir=session_state,
                workspace_dir=workspace_dir,
                platform_context_snapshot=platform_context_snapshot,
                on_progress=on_progress,
                on_protocol_event=on_protocol_event,
            )
        except BaseException as exc:
            await session._kill()
            # 起不来的 worker 临终说了什么，只有 spawn 它的这一方看得见（stderr 管道在
            # 我们手里）。写进日志，别让"exited before replying"成为唯一的线索。
            logger.error(
                "Harness worker for %s/%s did not come up (%s after spawn): %s "
                "[control address %s, spawn token %s…, pid %s, exit code %s]; "
                "worker stderr tail: %s",
                project_id, session_id,
                f"{asyncio.get_running_loop().time() - started:.1f}s",
                exc, control_address or "<stdio>", spawn_token[:8], process.pid,
                process.returncode, session.stderr_tail.strip()[-500:] or "<empty>",
            )
            if (isinstance(exc, HarnessSessionError) and exc.code == "harness_control_timeout"
                    and process.returncode is not None):
                # Only this new process was initialized. No research RPC can
                # be sent before _get_or_create returns it to the caller.
                raise HarnessStartupExited(exc, process.returncode) from exc
            raise
        return session

    async def _get_or_create(
        self,
        *,
        user: User,
        project_id: str,
        session_id: str,
        role_bindings: RoleBindings,
        platform_context_snapshot: dict | None,
        on_progress: ProtocolCallback,
        on_protocol_event: ProtocolCallback,
        require_mount_identity: bool = False,
    ) -> _ProjectHarnessSession:
        key = self._key(project_id, session_id)
        reasoning_backend(role_bindings)  # 缺主模型立刻报，别拖到 spawn
        platform_context_hash = _snapshot_hash(platform_context_snapshot)
        async with self._registry_for(self._key(project_id, session_id)):
            if str(project_id) in getattr(self, "_retiring_projects", set()):
                raise RuntimeError("Project deletion is in progress; no worker may be started")
            existing = self._sessions.get(key)
            if existing and not existing.alive:
                # A dead cached handle says nothing about the current lock owner.
                self._sessions.pop(key, None)
                existing = None
            if existing is None:
                # 注册表空缺 ≠ 没有 worker：上一代后端放手的那个可能还在 accept
                # 上等（见 `_adopt_locked`）。先接，接不到再 spawn。
                existing = await self._adopt_locked(
                    project_id, session_id, owner_user_id=user.id
                )
            if existing:
                # Older protocol-v2 workers cannot hash identity-bearing mounts.
                # Finish their own operation, then recycle them before a new turn.
                upgrade = require_mount_identity and not getattr(
                    existing, "supports_mount_identity", False
                )
                if upgrade and existing.paused:
                    raise HarnessSessionError("The project is waiting for an answer",
                                              code="pause_pending")
                decision = worker_context_decision(
                    same_context=existing.platform_context_hash == platform_context_hash,
                    runtime_compatible=not upgrade and (
                        getattr(existing, "model_binding_scope", "worker") == "request"
                    ),
                    conversation_in_flight=bool(getattr(existing, "inflight_request_id", ""))
                    or self._occupied(existing, project_id, session_id),
                )
                if decision == "respawn":
                    # 停靠中的 pause 随旧进程退场：立刻把那条 run 标成可恢复，
                    # 别让下一条消息去撞 HarnessSessionStaleError。
                    orphaned = existing.binding if existing.paused else None
                    await existing.terminate()
                    self._sessions.pop(key, None)
                    existing = None
                    if orphaned is not None and self._stale_binding_handler is not None:
                        await self._stale_binding_handler(orphaned)
            if existing:
                if existing.owner_user_id != user.id:
                    if existing.paused or self._occupied(existing, project_id, session_id):
                        raise HarnessSessionError(
                            "The active project session belongs to another initiating user"
                        )
                    await existing.terminate()
                    self._sessions.pop(key, None)
                    existing = None
                elif not existing.alive:
                    # 进程没了就丢掉它。会话是**磁盘上的对话记录**，不是这个
                    # 进程 —— 下面照常新建一个、把 checkpoint 读回来接着跑。
                    await existing.terminate()
                    self._sessions.pop(key, None)
                    existing = None
            if existing:
                return existing
            created = await self._new_session(
                user=user,
                project_id=project_id,
                session_id=session_id,
                role_bindings=role_bindings,
                platform_context_snapshot=platform_context_snapshot,
                on_progress=on_progress,
                on_protocol_event=on_protocol_event,
                )
            self._sessions[key] = created
            return created

    async def adopt_live_worker(
        self, project_id: str, session_id: str, *, owner_user_id: str
    ) -> bool:
        """启动时把一个还活着的 worker 接回注册表。接上了返回 True。

        接上之后 `live_binding` 就能看见它 —— 于是 `mark_orphaned_harness_runs`
        照它原来的判据自然放过这条 run（"还有主"）。**不改判无主的逻辑**，
        只是让"有主"这件事重新为真：机制接缝要接在既有判据上，不是再造一条。

        ## 这里曾经锁在一个不存在的属性上（2026-09-03 发现）

        原文是 `async with self._lock:` —— 管理器只有 `_registry_lock`。
        AttributeError 被唯一调用方的 `suppress(Exception)` 吞掉，adopted 恒为
        False：P0-4 的"先接后判"在生产里**一次都没接成过**，接不回来的 worker
        随后被启动对账 SIGTERM 掉，而 CI 全绿 —— 没有一条测试走过这个方法。
        「机制存在但没接到路径」。`test_startup_adopts_a_live_worker_through_
        the_real_entry` 从真入口（`mark_orphaned_harness_runs(reap_workers=True)`）
        钉住。
        """
        async with self._registry_for(self._key(project_id, session_id)):
            adopted = await self._adopt_locked(
                project_id, session_id, owner_user_id=owner_user_id
            )
            return adopted is not None

    async def _adopt_locked(
        self, project_id: str, session_id: str, *, owner_user_id: str
    ) -> _ProjectHarnessSession | None:
        """`_registry_lock` 已持有时，把这个 session 还活着的 worker 接回注册表。

        注册表空缺 ≠ 没有 worker（D10）：上一个后端放手（`detach_all`）或崩掉
        之后，worker 还攥着这个 session 的 flock、在 accept 上等。这时直接 spawn
        第二个，新 worker 抢锁失败以 `project_busy` 退场，用户看到的是"会话被
        占用" —— 而占用它的正是我们自己上一代放走的进程。所以凡是要 spawn 的
        地方，先问一句盘上有没有活的。接回来的会话绑定是空的（指纹、快照都
        不知道），`_get_or_create` 据此对空闲的走 respawn（op=terminate 体面
        退场、锁释放、再 spawn），对在飞的走 defer —— 既有判据，一个字不改。

        正主以 worker 自己的记录为准（活动文件里的 app_binding.user_id）：
        "为谁跑"的答案在干活的那个进程手里，不在来问的这个请求手里。
        """
        key = self._key(project_id, session_id)
        existing = self._sessions.get(key)
        if existing is not None:
            if existing.alive and getattr(existing.channel, "usable", False):
                return existing
            if existing.conversation_in_flight:
                return existing
            self._sessions.pop(key, None)
            await existing.detach()
        try:
            session = await reattach_session(
                project_id, session_id, owner_user_id=owner_user_id
            )
        except OSError as exc:
            # 盘上那行读不到（run 目录 stat 拒绝访问 —— lujy 10-15 的现场、PC 判据 1 复现）：
            # 这是持久化前提，不是调模型的前提（RFC_WORKER_START_IS_NOT_A_GATE §G2）。按「没有活的
            # worker」处理，照常 spawn；新 worker 自己会在同一个目录上探测、降级、报进 ready。
            # 此前这个 PermissionError 一路冒到 turn，整轮在起 worker 之前就死，code 退到 execution_failed。
            logger.warning(
                "cannot read the on-disk worker record for %s/%s (%s: %s); treating as no live worker",
                project_id, session_id, type(exc).__name__, exc,
            )
            return None
        if session is None:
            return None
        if session.binding is not None and session.binding.user_id:
            session.owner_user_id = session.binding.user_id
        self._sessions[key] = session
        # 接回来之后立刻把它正在跑的那一轮交给执行层去接（#785）。这里是**唯一**
        # 的接回落点 —— 启动对账（adopt_live_worker）与 spawn 前接回
        # （_get_or_create）都经过它，所以钩子只挂这一处；挂两处就是两份会
        # 各自演化的接线。钩子只起后台任务不 await（我们还在注册表锁里）；
        # 它自己出错不该把刚接回来的会话又弄丢。
        if self._adoption_handler is not None:
            try:
                self._adoption_handler(session)
            except Exception:  # noqa: BLE001 - 钩子的错不许拆掉接回本身
                logger.exception(
                    "Adoption handler failed for session %s/%s", project_id, session_id
                )
        return session

    async def rejoin(
        self,
        *,
        user_id: str,
        project_id: str,
        session_id: str,
        run_id: str,
        request_id: str,
        on_progress: ProtocolCallback,
        on_protocol_event: ProtocolCallback,
        before_wait: Callable[[], Awaitable[dict | None]] | None = None,
    ) -> dict:
        """接回一个别的后端发出去、此刻仍在飞的那一轮（#785）。

        与 `turn` / `answer` 同一条规矩：在注册表锁里核对身份，占用由
        `claim()` 持有 —— 于是 `is_occupied()` 在接回期间为真，`chat.py` 对这个
        会话的新消息走插话而不是开新轮，和它当初由上一个后端发起时一模一样。
        """
        async with self._registry_for(self._key(project_id, session_id)):
            session = self._sessions.get(self._key(project_id, session_id))
            if not session or not session.alive:
                raise HarnessSessionStaleError("The Harness worker to rejoin is no longer alive")
            binding = session.binding
            if binding is None or binding.run_id != run_id or binding.user_id != user_id:
                raise HarnessSessionStaleError(
                    "The live Harness worker is not bound to this user and Run"
                )
        async with session.claim():
            # Check at the point of use: another collector may have settled
            # this request while we waited for its operation claim.
            if session.inflight_request_id != request_id:
                raise HarnessSessionStaleError(
                    f"Harness worker is not running turn {request_id} any more"
                )
            return await session.rejoin(
                request_id=request_id,
                on_progress=on_progress,
                on_protocol_event=on_protocol_event,
                before_wait=before_wait,
            )

    async def reset_conversation(self, project_id: str, session_id: str) -> dict:
        """清这个 Session 的对话历史。

        没有活进程时**不是错误**：进程不在，下次起来本来就会从磁盘重建对话。
        这时直接把磁盘上的对话记录清掉即可（由调用方做），这里如实返回
        没有活运行时。
        """
        key = self._key(project_id, session_id)
        async with self._registry_for(key):
            session = self._sessions.get(key)
        if session is None or not session.alive:
            return {"status": "no_live_runtime"}
        return await session.reset_conversation()

    def has_live_runtime(self, project_id: str, session_id: str) -> bool:
        """这个 Session 现在有没有活着的执行进程。

        `paused_binding` 只回答"有没有**停在 pause 上**的活进程"，回答不了
        "进程还在但空闲"。而 harness 会话进程是**跨轮保活**的：上一轮 failed
        之后进程照样活着，等下一条消息。恢复判据必须看得见这种状态，否则会在
        进程活着时多开一条接续会话。
        """
        session = self._sessions.get(self._key(project_id, session_id))
        return bool(session and session.alive)

    def observer_for(self, project_id: str, session_id: str, run_id: str):
        session = self._sessions.get(self._key(project_id, session_id))
        if session and session.alive and session.binding and session.binding.run_id == run_id:
            return session
        return None

    def owns_request(self, project_id: str, session_id: str, run_id: str, request_id: str) -> bool:
        """Positive ownership of this exact RPC, independent of its observer."""
        session = self._sessions.get(self._key(project_id, session_id))
        return bool(session and session.alive and session.binding
                    and session.binding.run_id == run_id
                    and session.inflight_request_id == request_id)

    def paused_binding(self, project_id: str, session_id: str) -> AppRunBinding | None:
        """它**停下来等人**了吗 —— 只服务于"能不能把答案递进去"。"""
        session = self._sessions.get(self._key(project_id, session_id))
        if session and session.alive and session.paused:
            return session.binding
        return None

    def paused_offer_id(self, project_id: str, session_id: str) -> str | None:
        """此刻停着的那次呈递的身份；没有停着的 pause（或运行时没报）就是 None。"""
        session = self._sessions.get(self._key(project_id, session_id))
        if not (session and session.alive and session.paused):
            return None
        return session.offer_id

    def paused_expired_offer_ids(self, project_id: str, session_id: str) -> tuple[str, ...]:
        """当前审批呈递续发自哪些已过期的 offer_id（用于区分超时续发与新问题顶替）。"""
        session = self._sessions.get(self._key(project_id, session_id))
        if not (session and session.alive and session.paused):
            return ()
        return tuple(getattr(session, "expired_offer_ids", ()) or ())

    def pending_reviews_for_project(self, project_id: str) -> list[PendingReview]:
        """Only workers acknowledging support on sync can receive review requests."""
        return [
            target
            for session in list(self._sessions.values())
            if session.project_id == project_id
            and session.alive
            and (target := session.pending_review()) is not None
        ]

    def science_goal_worker(self, project_id: str, session_id: str):
        session = self._sessions.get(self._key(project_id, session_id))
        return session if session and session.alive else None

    async def sync_science_goal(
        self, project_id: str, session_id: str, goal: dict, autonomy: object,
    ) -> None:
        """Management RPC, without waiting for or consuming the active turn."""
        # If a worker is starting, let it register before the immediate update.
        async with self._registry_for(self._key(project_id, session_id)):
            session = self.science_goal_worker(project_id, session_id)
        if session is None:
            return
        session.apply_science_goal(goal)
        session._authorize(autonomy)
        await session.sync_scope(
            include_binding=session.paused or self.is_occupied(project_id, session_id)
        )

    def is_occupied(self, project_id: str, session_id: str) -> bool:
        """这个会话此刻**有没有一次操作在飞** —— 从锁推导，全平台一个真相源。

        ## 为什么需要这个方法（wangd 2026-08-21 实测）

        「会话忙不忙」此前有两个真相源，而它们会**方向相反地各错一边**：

        - `api/v1/chat.py` 问**库里 run 行的状态**，用来决定一句话该走插话
          还是开新一轮；
        - `_get_or_create` 问**内存里的 operation lock**，用来决定收不收这一轮。

        8-21 现场：一个 unattended worker 停靠在 4 小时的复查间隔上（还活着、
        还攥着锁），而它那条顶层 run 早在 3 小时前就被平台盖成 `incomplete`。
        库说「空闲」→ 用户的话被当成新一轮；锁说「忙」→ 新一轮被拒收。真实
        状态是第三种（「停靠等唤醒」），两边都表达不出来。用户读到的是
        「平台在记录这次运行时撞上了内部错误」。

        判据只能有一个，而且只能是**锁** —— run 行是平台对 worker 的转述，
        锁是 worker 自己的现场。转述和现场分叉时，现场是对的那个。

        ## 它回答的不是"在不在算"

        锁被持有 ≠ 有计算在飞（停靠中的 worker 什么都没算）。这个方法答的是
        「这一刻别人能不能开新一轮」，也就是 RFC D10 三拆里的**所有权/占用**
        那一维。「在不在算」是另一个问题（活动自报 + 心跳租约），别合并。

        ## 接回来的会话，锁在**它**手里不在我们手里（2026-08-23 补）

        `_operation_lock` 量的是"**这个后端进程**有没有一次 RPC 在飞"。后端
        重启之后它必然是空的 —— 可 worker 手里那一轮还在跑。只问锁，接回来的
        会话就会被判成空闲，用户的下一句话变成一次新 turn，而它其实该是插话。

        所以判据是"锁 **或** 它自己说在干活"。两者都是现场，不是转述：一个
        是我们自己的现场，一个是 worker 落在盘上的自报。没有自报（老 worker）
        时只剩锁 —— 如实退化，不猜。
        """
        session = self._sessions.get(self._key(project_id, session_id))
        if not (session and session.alive):
            return False
        return self._occupied(session, project_id, session_id)

    @staticmethod
    def _occupied(session: _ProjectHarnessSession, project_id: str, session_id: str) -> bool:
        """锁 **或** worker 自报 —— `is_occupied` 与 `_get_or_create` 共用的那一份判据。

        分开各写一遍的话，`_get_or_create` 只问锁：接回来的会话锁在 worker 手里
        不在我们手里，一次正跑着几小时研究的会话会被判成空闲 → 绑定不同 →
        respawn → terminate 掉一次真研究。一个问题一个真相源。
        """
        if session.conversation_in_flight or getattr(session, "inflight_request_id", ""):
            return True
        activity = read_worker_activity(project_id, session_id)
        return bool(activity and activity.occupied)

    async def deliver(
        self,
        *,
        project_id: str,
        session_id: str,
        kind: str,
        text: str,
        author: str = "user",
        message_id: str = "",
        run_id: str = "",
    ) -> dict:
        """把一句话送给这个会话正在跑的那一轮（P1-2）。

        没有活 worker 时抛 `ValueError` —— 那是**唯一**合法的拒收（D10：
        可寻址恒真，唯一的例外是"没有工作区/没有人在跑"）。忙不忙**不是**
        拒收理由：忙恰恰是这条路存在的理由。
        """
        session = self._sessions.get(self._key(project_id, session_id))
        if session is None or not session.alive:
            raise NothingRunning("当前没有正在运行的执行。", en="Nothing is running in this Session.")
        if run_id and (not session.binding or session.binding.run_id != run_id):
            raise ValueError("The target execution is no longer current")
        return await session.deliver(
            kind=kind, text=text, author=author, message_id=message_id, run_id=run_id
        )

    async def resume_completion(self, *, project_id: str, session_id: str, run_id: str) -> None:
        session = self._sessions.get(self._key(project_id, session_id))
        if session is None or not session.alive:
            raise NothingRunning("运行时已离线，需先恢复原运行。", en="Restore the original runtime before continuing.")
        await session.resume_completion(run_id)

    async def broadcast_autonomy(
        self, project_id: str, autonomy: object, *, db: AsyncSession
    ) -> list[str]:
        """项目档位改了 —— 推给这个项目下**每一个**活着的会话。返回收到的会话 id。

        ## 为什么必须推

        档位的真相源是 `project_configs` 那一行，而 worker 手里只有一份**派发
        时**的快照。派发只发生在有人说话的时候：一轮无人值守跑几十分钟、经过
        十几个决策点，中间一次派发都没有。于是 UI 上白纸黑字改成了「连续」，
        13:39 的决策照样停下问人（2026-08-23 会话 e46448f0 实测）。

        「机制存在但没接到路径」在这里的形态很纯粹：接收端（`_apply_request_scope`）
        一直挂在必经点上，只是没有任何东西在配置变化时**走一次**那个必经点。

        推不动的会话（进程没了 / 超时）不抛 —— 它们下一次派发自然会带上新档位，
        而设置本身已经落库了。这里只负责"活着的现在就跟上"。
        """
        updated: list[str] = []
        authorized = tuple(
            sorted(set(getattr(autonomy, "authorized_risk_classes", ()) or ()))
        )
        active: dict[str, bool] = {}
        binding_updates: list[tuple[_ProjectHarnessSession, AppRunBinding, RunAttempt]] = []
        from app.services.harness_contract import sandbox_module

        sandbox = sandbox_module()
        invalid = {}

        def checked(attempt, binding):
            manifest = sandbox.parse_manifest(attempt.sandbox_manifest)
            if (manifest.sha256 != attempt.sandbox_manifest_hash
                    or manifest.attempt_id != str(attempt.id)
                    or manifest.run_id != binding.run_id
                    or attempt.project_id != project_id or attempt.session_id != binding.session_id):
                raise sandbox.SandboxContractError("Inconsistent worker capability")
            return manifest

        # Authorization is part of the frozen capability. Active/paused work
        # gets a new authoritative Attempt row before the sync RPC; idle
        # sessions have no operation to protect and simply drop their stale
        # binding until the next turn creates its own Attempt.
        for session in list(self._sessions.values()):
            if session.project_id != project_id or not session.alive:
                continue
            is_active = (
                session.paused or bool(getattr(session, "inflight_request_id", ""))
                or self.is_occupied(session.project_id, session.session_id)
            )
            active[session.session_id] = is_active
            binding = session.binding
            if not is_active or binding is None or not binding.sandbox_attempt_id:
                continue
            current = await db.get(RunAttempt, binding.sandbox_attempt_id)
            if (current is None or not isinstance(current.sandbox_manifest, dict)
                    or session.session_id != binding.session_id
                    or current.sandbox_manifest_hash != binding.sandbox_manifest_hash):
                invalid[session.session_id] = binding
                continue
            try:
                parsed = checked(current, binding)
            except (ValueError, TypeError):
                invalid[session.session_id] = binding
                continue
            if parsed.authorized_risk_classes == authorized:
                continue
            latest = await db.scalar(
                select(RunAttempt)
                .where(
                    RunAttempt.tenant_id == current.tenant_id,
                    RunAttempt.run_id == current.run_id,
                )
                .order_by(RunAttempt.attempt_no.desc())
                .limit(1)
                .with_for_update()
            )
            if latest is None:
                continue
            try:
                # An old answer path may have left a newer, empty lease.
                source = checked(latest, binding) if latest.sandbox_manifest else parsed
            except (ValueError, TypeError):
                invalid[session.session_id] = binding
                continue
            if source.mounts != parsed.mounts or source.mount_ids != parsed.mount_ids:
                invalid[session.session_id] = binding
                continue
            if source.authorized_risk_classes == authorized:
                binding_updates.append((session, binding, latest))
                continue
            replacement = RunAttempt(
                tenant_id=latest.tenant_id,
                workspace_id=latest.workspace_id,
                project_id=latest.project_id,
                session_id=latest.session_id,
                run_id=latest.run_id,
                attempt_no=latest.attempt_no + 1,
                status=AttemptStatus.LEASED,
                worker_id=f"scope-sync:{uuid4().hex}",
            )
            db.add(replacement)
            await db.flush()
            manifest = sandbox.SandboxManifest(
                attempt_id=str(replacement.id),
                run_id=source.run_id,
                mounts=source.mounts,
                resource_writes=source.resource_writes,
                mount_ids=source.mount_ids,
                image_id=source.image_id,
                ceiling=source.ceiling,
                network_mode=source.network_mode,
                security_profile=source.security_profile,
                authorized_risk_classes=authorized,
                queue_limit=source.queue_limit,
                version=source.version,
                backend=source.backend,
            )
            manifest.validate()
            now = datetime.now(UTC)
            replacement.sandbox_manifest = manifest.canonical_payload()
            replacement.sandbox_manifest_hash = manifest.sha256
            replacement.heartbeat_at = now
            replacement.lease_until = now + timedelta(
                seconds=_liveness.ACTIVITY_LEASE_SECONDS
            )
            for superseded in (current, latest):
                superseded.status = AttemptStatus.RELEASED
                superseded.exit_reason = "sandbox_authorization_changed"
                superseded.ended_at = now
            binding_updates.append((session, binding, replacement))
        await db.commit()
        for session, binding, replacement in binding_updates:
            if session.binding is not binding:
                continue
            session.binding = replace(
                binding,
                sandbox_attempt_id=str(replacement.id),
                sandbox_manifest=dict(replacement.sandbox_manifest),
                sandbox_manifest_hash=replacement.sandbox_manifest_hash or "",
            )
        # 按会话自己记着的 project_id 挑，不去解析注册表的 key —— key 是
        # `tenant:project:session`，拿字符串前缀去猜它的结构，改一次布局就静默
        # 漏掉全部会话（而"没推成"和"没有活会话"长得一模一样）。
        for session in list(self._sessions.values()):
            if session.project_id != project_id or not session.alive:
                continue
            if session.session_id in invalid:
                # A missing drive must never keep other sessions from receiving
                # revocations. Stop only the affected run, without rebinding it.
                logger.warning("Invalid frozen mounts for session %s", session.session_id)
                session.supports_review_pending = False
                if session.binding is invalid[session.session_id]:
                    with suppress(HarnessSessionError, OSError, TimeoutError):
                        await session.deliver(kind="stop", text="sandbox_mount_changed",
                                              run_id=session.binding.run_id)
                continue
            session._authorize(autonomy)
            try:
                await session.sync_scope(
                    include_binding=active.get(session.session_id, False)
                )
            except Exception:  # noqa: BLE001 —— 推不动不是设置失败
                logger.warning(
                    "Autonomy change could not be pushed to live session %s;"
                    " it will pick it up on its next dispatch",
                    session.session_id, exc_info=True,
                )
                continue
            updated.append(session.session_id)
        return updated

    def live_binding(self, project_id: str, session_id: str) -> AppRunBinding | None:
        """它**还有没有活体进程** —— 不问停没停下来。

        和 `paused_binding` 是两个问题，别合并（2026-08-11）：

        `mark_orphaned_harness_runs` 要判的是"这条 run 还有主吗"，却一直调
        `paused_binding`。启动时注册表是空的，多出来的 `paused` 条件不显形；
        可它意味着那个函数**只能在启动时调** —— 随时调会把一个正在干活的
        running run 判成尸体。

        代价就是 2026-08-11 那条 run：后端一直活着，harness 子进程死了，
        DB 里它 `running` 了一小时四十分钟，UI 上看着在干活，会话级锁占着，
        没有任何东西会发现。孤儿检测挂在"进程重启"这个事件上，而孤儿的成因
        不是进程重启。

        （同一个函数上出现过同款：以前还要求 `resumable is True`，而
        "能不能续"和"要不要回收尸体"方向正好相反。注释还在下面。）
        """
        session = self._sessions.get(self._key(project_id, session_id))
        if session and session.alive:
            return session.binding
        return None

    async def resource_notice(
        self, project_id: str, session_id: str, run_id: str, lang: str
    ) -> dict | None:
        key = self._key(project_id, session_id)
        session = self._sessions.get(key)
        if not session or not session.alive or session.execution_target != "local":
            return None
        binding = session.binding
        if not binding or binding.run_id != run_id or binding.session_id != session_id:
            return None
        pid = session.process.pid if session.process is not None else session.worker.pid
        notice = await session.resources.notice(pid, run_id, binding.sandbox_attempt_id, lang)
        # The same long-lived worker may have moved to another turn during the sample.
        if self._sessions.get(key) is session and session.binding is binding and session.alive:
            return notice
        return None

    def has_live_run(self, run_id: str) -> bool:
        """Positive in-memory ownership evidence for an exact App Run."""
        return any(
            session.alive
            and session.binding is not None
            and session.binding.run_id == run_id
            for session in self._sessions.values()
        )

    async def turn(
        self,
        *,
        user: User,
        project_id: str,
        conversation_id: str,
        run_id: str,
        session_id: str,
        message: str,
        role_bindings: RoleBindings,
        platform_context_snapshot: dict | None = None,
        on_progress: ProtocolCallback,
        on_protocol_event: ProtocolCallback,
        autonomy: object | None = None,
        science_goal: dict | None = None,
        sandbox_attempt: RunAttempt | None = None,
        research_deadline: dict | None = None,
        research_context: dict | None = None,
        network_review: dict | None = None,
        system_continuation: bool = False,
        cancelled_run_ids: tuple[str, ...] = (),
    ) -> dict:
        # 一个对象带两个事实（要不要无人值守 / 预授权哪些高危类别），
        # 因为它们来自**同一次**配置读取。拆成两个参数就会出现"模式开着、
        # 授权范围丢了"这种半开状态，而两边都不报错。
        continue_turns = bool(getattr(autonomy, "unattended", False))
        manifest = sandbox_attempt.sandbox_manifest if sandbox_attempt else None
        require_identity = bool(manifest and any(
            "identity" in mount for mount in manifest.get("mounts", ())
        ))
        session = await self._get_or_create(
            require_mount_identity=require_identity,
            user=user,
            project_id=project_id,
            session_id=session_id,
            role_bindings=role_bindings,
            platform_context_snapshot=platform_context_snapshot,
            on_progress=on_progress,
            on_protocol_event=on_protocol_event,
        )
        if require_identity and not session.supports_mount_identity:
            raise HarnessSessionError(
                "This worker cannot verify mount identity. Finish pending work and restart it.",
                code="runtime_environment_broken",
            )
        session._authorize(autonomy)
        if science_goal:
            session.apply_science_goal(science_goal)
        # 占用取得和释放在**同一个 with** 里 —— 不存在"忘了清"这条路径。
        async with session.claim():
            return await session.turn(
                binding=AppRunBinding(
                    user.id,
                    conversation_id,
                    run_id,
                    session_id,
                    str(sandbox_attempt.id) if sandbox_attempt else "",
                    dict(sandbox_attempt.sandbox_manifest or {}) if sandbox_attempt else None,
                    str(sandbox_attempt.sandbox_manifest_hash or "") if sandbox_attempt else "",
                    research_deadline,
                    research_context,
                    network_review,
                ),
                message=message,
                on_progress=on_progress,
                on_protocol_event=on_protocol_event,
                # run_unattended drives continuation. The worker still applies
                # the separately declared approval mode at every decision.
                unattended=continue_turns,
                **({"background_curation": True} if background_curation_enabled(user) else {}),
                **({"science_goal": science_goal} if science_goal else {}),
                system_continuation=system_continuation,
                **({"cancelled_run_ids": cancelled_run_ids} if cancelled_run_ids else {}),
            )

    async def answer(
        self,
        *,
        user: User,
        project_id: str,
        conversation_id: str,
        run_id: str,
        session_id: str,
        answer: str,
        choice: dict | None = None,
        text_offer_id: str | None = None,
        interface_language: str = "zh",
        review_pending: PendingReview | None = None,
        on_progress: ProtocolCallback,
        on_protocol_event: ProtocolCallback,
        autonomy: object | None = None,
        science_goal: dict | None = None,
        sandbox_attempt: RunAttempt | None = None,
        research_deadline: dict | None = None,
    ) -> dict:
        async with self._registry_for(self._key(project_id, session_id)):
            session = self._sessions.get(self._key(project_id, session_id))
            if not session or not session.alive:
                raise HarnessSessionStaleError(
                    "The paused Harness process was lost and cannot be resumed"
                )
            if session.owner_user_id != user.id:
                raise HarnessSessionError("Only the initiating user can answer this live pause")
            # 这里从前还有一道 `busy → session_busy`（D10 删除清单）。删掉的
            # 理由不是"忙了也让它过"，是**这个问题下面那层答得更准**：
            # `session.answer()` 要求 paused + binding 对得上 + pause_id 还在，
            # 三条任一不成立就如实抛 stale。而"有轮在飞"本身不是拒绝答复的
            # 理由 —— 它只意味着这次答复排在后面（会话面在 worker 里是排队的）。
            #
            # 留着它的代价是真的：它把一个可以排队的请求变成一句"会话被占用"，
            # 而用户手里那个 pause 是**平台自己请他来答的**。
        # 答复也是一次派发 —— 同样按**这一刻**库里的授权范围来。人答复的这一刻
        # 恰恰是人在场、能改授权的一刻；把它排除在外，一个空授权起跑的 run
        # 就永远拿不到后来给的授权。
        # A queued review must never overwrite a newer settings broadcast.
        if review_pending is None:
            session._authorize(autonomy)
        if science_goal:
            session.apply_science_goal(science_goal)
        async with session.claim():
            return await session.answer(
                binding=AppRunBinding(
                    user.id,
                    conversation_id,
                    run_id,
                    session_id,
                    str(sandbox_attempt.id) if sandbox_attempt else "",
                    dict(sandbox_attempt.sandbox_manifest or {}) if sandbox_attempt else None,
                    str(sandbox_attempt.sandbox_manifest_hash or "") if sandbox_attempt else "",
                    research_deadline,
                ),
                answer=answer,
                choice=choice,
                allow_continuation=bool(getattr(autonomy, "unattended", False)),
                interface_language=interface_language,
                **({"text_offer_id": text_offer_id} if text_offer_id else {}),
                **({"review_pending": review_pending} if review_pending is not None else {}),
                on_progress=on_progress,
                on_protocol_event=on_protocol_event,
            )




    async def interrupt_run(self, *, user_id: str, project_id: str,
                            session_id: str, run_id: str, reason: str) -> dict:
        session = self._sessions.get(self._key(project_id, session_id))
        binding = session.binding if session and session.alive else None
        if binding is None or binding.run_id != run_id or binding.session_id != session_id:
            raise ValueError("the requested execution is no longer current")
        return await session.deliver(kind="stop", text=reason, author=user_id, run_id=run_id)

    async def terminate_project(self, project_id: str, session_ids: list[str]) -> None:
        """Fence new starts, reconnect owned workers, and verify their exit."""
        async with self._registry_lock:
            if not hasattr(self, "_retiring_projects"):
                self._retiring_projects = set()
            self._retiring_projects.add(str(project_id))
            for session_id in session_ids:
                key = self._key(project_id, session_id)
                if key not in self._sessions:
                    await self._adopt_locked(project_id, session_id, owner_user_id="")
            for key, session in list(self._sessions.items()):
                if str(session.project_id) != str(project_id):
                    continue
                try:
                    await asyncio.wait_for(session.terminate(), timeout=15)
                except TimeoutError:
                    await session._kill()
                if session.worker.alive:
                    raise RuntimeError(f"Project worker {session.session_id} did not terminate")
                self._sessions.pop(key, None)

    async def terminate_user(self, user_id: str) -> list[AppRunBinding]:
        """Terminate a user's processes and return pauses made stale by that action."""
        stale_bindings: list[AppRunBinding] = []
        async with self._registry_lock:
            targets = [
                (key, session)
                for key, session in self._sessions.items()
                if session.owner_user_id == user_id
            ]
            for key, session in targets:
                await session.terminate()
                if session.paused and session.binding:
                    stale_bindings.append(session.binding)
                self._sessions.pop(key, None)
        return stale_bindings

    async def retire_idle_for_workspace_migration(self, project_id: str, session_id: str, owner_user_id: str) -> None:
        """Retire an idle legacy process; live turns and pending questions survive."""
        async with self._registry_for(self._key(project_id, session_id)):
            key = self._key(project_id, session_id)
            existing = self._sessions.get(key)
            if existing is None:
                existing = await self._adopt_locked(project_id, session_id, owner_user_id=owner_user_id)
            if existing is None:
                return
            activity = read_worker_activity(project_id, session_id)
            if activity is None or activity.state != "idle" or existing.conversation_in_flight or existing.paused:
                return
            await existing.terminate()
            self._sessions.pop(key, None)

    async def terminate_session(self, project_id: str, session_id: str) -> None:
        """Terminate a single session's worker (if running) without retiring sibling sessions."""
        async with self._registry_for(self._key(project_id, session_id)):
            key = self._key(project_id, session_id)
            existing = self._sessions.get(key)
            if existing is None:
                existing = await self._adopt_locked(project_id, session_id, owner_user_id="")
            if existing is None:
                return
            try:
                await asyncio.wait_for(existing.terminate(), timeout=15)
            except TimeoutError:
                await existing._kill()
            self._sessions.pop(key, None)

    async def terminate_all(self) -> None:
        """显式地把所有会话**结束**：发 terminate，退不了就杀。

        给测试收尾和运维手工用的全终止，**不是关机路径**。后端自己退场走
        `detach_all()` —— 关机不是任何一个会话的结束（RFC 异步运行时 P0）。
        """
        async with self._registry_lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
            for session in sessions:
                await session.terminate()

    async def detach_all(self) -> int:
        """后端退场：放开所有 worker，一个都不终止。返回放开了几个。

        注册表在这里清空只是本进程的记账；这些 run 有没有主，由下一个后端
        启动时按注册表行**现算**（`mark_orphaned_harness_runs` 先接后判），
        这里不写任何判决。
        """
        async with self._registry_lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        # 并发放手：每个 worker 的回执各等各的（`_RELEASE_ACK_TIMEOUT_S`），关机最多
        # 多等一个上限，不是 N 个。
        outcomes = await asyncio.gather(
            *(session.detach() for session in sessions), return_exceptions=True
        )
        released = 0
        for session, outcome in zip(sessions, outcomes, strict=True):
            if isinstance(outcome, Exception):
                # 这个循环的**全部意义**是"放开所有 worker，一个都不终止"。
                # 从前顺序循环让第一个异常把后面每一个都带走：2026-09-16 实测，
                # `release()` 在 uvloop 上抛 AttributeError → 第一个 worker
                # 之后**一个都没 detach**，收尾报 `Application shutdown failed`，
                # 而"部署不动 worker"的承诺就是在这里被静默作废的（9 次）。
                #
                # 一个工作区（这里是一个 worker）的判决不是整个后端的。
                # 失败要出声、但只赔上它自己。
                logger.error(
                    "detach failed for %s/%s — 其余 worker 照常放手",
                    session.project_id, session.session_id, exc_info=outcome,
                )
                continue
            if isinstance(outcome, BaseException):
                raise outcome  # 取消 / 退出不是"这一个 worker 失败了"，照原样往上走
            released += 1
        if released != len(sessions):
            logger.error(
                "收尾放手：%d/%d 个 worker 放开了，其余见上面的异常",
                released, len(sessions),
            )
        return released

    @property
    def active_count(self) -> int:
        return sum(1 for session in self._sessions.values() if session.alive)

    def is_anyone_working(self) -> bool:
        """此刻有没有计算在飞 —— 组织服务器夜里自己升级之前问的就是这一句。

        `active_count` 答不了：它数的是**活着的 worker**，一个空闲着的 worker 也算
        （node20 上没人用的时候它报 5）。这里问的是两件事：本进程手里有没有一次会话
        RPC 在飞，和每个活着的 worker 自报的活动（`core.worker_activity`）。

        **说不清就算在忙**：没自报过（老 worker）或租约过期（`unknown`）都算占用 ——
        把一个几小时的研究当成空闲、在它底下把服务器换掉，代价远大于晚一天升级。
        """
        for session in list(self._sessions.values()):
            if not session.alive:
                continue
            if session.conversation_in_flight:
                return True
            activity = read_worker_activity(session.project_id, session.session_id)
            if activity is None or activity.occupied:
                return True
        return False


async def probe_runtime_environment(*, self_heal: bool = False) -> str | None:
    """worker 执行环境健康探针。返回 None = 健康；字符串 = 问题与出路。

    「继续会话」在实现上是「拉起一个进程」，而进程的前置条件（解释器、依赖、
    harness checkout）都是在**别的时刻**建立的 —— 建立与使用之间它们随时会
    坏（2026-08-21：.venv 指着被卸载的 anaconda，唯一活着的 worker 被登出
    杀掉后，每条消息都撞 "HARNESS_PYTHON is not an executable file"）。

    出路只有一条：**在启动时证明 worker 能起来**，坏了先自愈一次（uv sync
    --frozen），仍坏就拒绝启动并给出修复命令。用户永远不该是第一个发现
    执行环境坏了的人。
    """
    root = Path(settings.harness_root).expanduser()
    python = the_interpreter_that_runs_the_harness()

    async def _probe() -> str | None:
        if not (root / "core" / "agent_loop.py").is_file():
            return f"HARNESS_ROOT={root} 不是一个 harness checkout（缺 core/agent_loop.py）"
        if not Path(python).is_file():
            return (
                f"HARNESS_PYTHON={python} 不存在（常见原因：venv 的基础解释器"
                "被删，例如 anaconda 卸载后符号链接断掉）"
            )
        proc = await asyncio.create_subprocess_exec(
            python,
            "-c",
            "import platform_runtime",
            cwd=str(root),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            **harness_module("shared.lib.process_control").background_spawn_kwargs(),
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=90)
        except TimeoutError:
            with suppress(ProcessLookupError):
                proc.kill()
            return "worker 解释器 import platform_runtime 超时（90s）"
        if proc.returncode != 0:
            detail = stderr.decode("utf-8", errors="replace").strip()[-500:]
            return f"worker 解释器起不来：{detail}"
        return None

    problem = await _probe()
    if problem is None:
        return None
    fix = f"修复：cd {root} && uv sync --frozen，然后重启"
    if not self_heal:
        return f"{problem}。{fix}"
    import shutil as _shutil

    uv = _shutil.which("uv")
    if uv is None:
        return f"{problem}。机器上没有 uv，无法自动重建。{fix}"
    logger.warning("Harness runtime broken (%s); attempting `uv sync --frozen` once", problem)
    heal = await asyncio.create_subprocess_exec(
        uv,
        "sync",
        "--frozen",
        cwd=str(root),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        **harness_module("shared.lib.process_control").background_spawn_kwargs(),
    )
    try:
        output, _ = await asyncio.wait_for(heal.communicate(), timeout=600)
    except TimeoutError:
        with suppress(ProcessLookupError):
            heal.kill()
        return f"{problem}。自愈超时（uv sync 600s 未完成）。{fix}"
    healed = await _probe()
    if healed is None:
        logger.warning("Harness runtime self-heal succeeded (uv sync --frozen)")
        return None
    tail = output.decode("utf-8", errors="replace").strip()[-300:]
    return f"{healed}。已尝试 `uv sync --frozen` 自愈未果（{tail}）。{fix}"


harness_session_manager = HarnessSessionManager()


_STATES_REQUIRING_LIVE_RUNTIME = tuple(
    status.value for status in REQUIRES_LIVE_RUNTIME_STATUSES
)


async def mark_orphaned_harness_runs(
    db: AsyncSession,
    *,
    run_ids: set[str] | None = None,
    reap_workers: bool = False,
    exclude_project_ids: Collection[str] = (),
) -> int:
    """App Server 注册表丢失后，把所有需要活体进程的 Run 标成可恢复。

    ⚠️ 不是只标"等人"的那种：`running` 的 run 一样需要活进程，进程没了它就是
    一具尸体，而且比 waiting_human 更隐蔽 —— UI 上它看起来"正在跑"。
    """
    if run_ids is not None and not run_ids:
        return 0
    query = select(Run).where(Run.status.in_(_STATES_REQUIRING_LIVE_RUNTIME))
    if reap_workers:
        # The session, not a historical projection or a child, owns one
        # worker. Rank *all* roots before filtering active statuses. Otherwise
        # a completed turn would expose an older running row on every boot.
        roots = select(
            Run.id,
            func.row_number().over(
                partition_by=(Run.tenant_id, Run.project_id, Run.session_id),
                order_by=(Run.created_at.desc(), Run.id.desc()),
            ).label("position"),
        ).where(Run.parent_run_id.is_(None)).subquery()
        query = query.where(Run.id.in_(select(roots.c.id).where(roots.c.position == 1)))
    if exclude_project_ids:
        # An unreadable workspace catalogue leaves the worker location unknown.
        query = query.where(Run.project_id.not_in(exclude_project_ids))
    # ── 先接、后判（RFC 异步运行时 P0-4）─────────────────────────────────
    #
    # 原来这里的前提是"App Server 重启 ⇒ worker 必然也没了"，因为 worker 是
    # 后端的子进程、命令面是 stdin，后端一死它跟着死。P0-1~P0-3 之后这个前提
    # **不再成立**：worker 自成进程组、事件落盘、命令面是 socket，它可能正跑
    # 着一个几小时的实验。
    #
    # 所以在判"无主"之前，先给每条 run 一次接回来的机会。接上了它就重新
    # 出现在 `live_binding` 里，下面那条既有判据自然放过它 —— 判无主的逻辑
    # 一个字不改（机制接缝要接在既有判据上，别再造一条平行的）。
    if reap_workers:
        for candidate in list((await db.execute(query)).scalars().all()):
            # owner 必须重建对：它是"别让 B 抢走 A 正在跑的会话"那道判据的
            # 依据。填错的两个方向都很难看 —— 正主被当成外人拒掉，或者他的
            # 活 worker 被当成陌生人的直接 terminate 掉。
            # Run 表没有用户列，所以从 Session 投影重建，回退顺序写明：
            # 发起者 → 创建者。
            projection = await db.scalar(
                select(SessionProjection).where(
                    SessionProjection.tenant_id == candidate.tenant_id,
                    SessionProjection.project_id == candidate.project_id,
                    SessionProjection.session_id == candidate.session_id,
                )
            )
            owner = (
                (projection.initiating_user_id if projection else None)
                or (projection.created_by_user_id if projection else None)
                or ""
            )
            if not owner:
                continue  # 认不出正主就不接 —— 交给原路径按常规处理，别乱认领
            adopted = False
            with suppress(Exception):  # 接不回来不该拦住整个启动对账
                adopted = await harness_session_manager.adopt_live_worker(
                    candidate.project_id, candidate.session_id, owner_user_id=owner
                )
            if adopted:
                # 接回来的 worker 已经 idle 时它自己把绑定清掉了（"从不更新的字段
                # 不是事实"）—— 可这条 run 可能正是它在没人听时跑完的那一轮：终止
                # result 躺在 events.jsonl 里，只是没人记账。那不是"无主"，是"有主
                # 但账没记"。这里先把主认回来，接回钩子（#785）随后从盘上收尾；
                # 不认的话下面那道既有判据会把一条已经跑完的研究判成尸体，还把
                # 一个好好的空闲 worker 回收掉。盘上没有它的 result 才轮到"无主"。
                live = harness_session_manager._sessions.get(
                    harness_session_manager._key(candidate.project_id, candidate.session_id)
                )
                if live is not None and live.binding is None:
                    finished, _request_id = await asyncio.to_thread(
                        terminal_result_on_disk, candidate,
                    )
                    if live.binding is not None or not live.alive:
                        continue
                    if finished is not None:
                        live.binding = AppRunBinding(
                            owner, candidate.session_id, candidate.id, candidate.session_id
                        )
                # The adoption handler owns replay, after its live observer is
                # registered. Replaying here as well created a second writer
                # racing that handler and its socket reader during startup.
    if run_ids is not None:
        query = query.where(Run.id.in_(run_ids))
    runs = list((await db.execute(query)).scalars().all())
    changed = 0
    for run in runs:
        summary = run.summary if isinstance(run.summary, dict) else {}
        # 曾经这里还要求 executionKernel == "formal_harness" 且 resumable is True。
        # 两个判据都用错了地方：
        #   · `resumable` 回答的是"这个**暂停**能不能续"，拿它当"要不要回收
        #     尸体"的门，方向正好反了 —— 一个跑死的 run 恰恰不 resumable，
        #     却最该被回收。
        #   · executionKernel 在旧 run 上根本没写（实测那 6 个 running 的
        #     两个字段都是空），于是它们**永远**通不过这道门。
        # 现在唯一的判据就是本函数的语义：这个状态需要活体进程，而注册表里
        # 没有它 → 无主。哪个内核跑的、能不能续，都是回收**之后**的问题。
        if summary.get("executionKernel") not in (None, "", "formal_harness"):
            continue
        # 子节点 run 不由**自己的** binding 判活 —— 它压根不会有。
        #
        # 2026-08-12：子节点 run 从这天起有了自己的 Run 行（`<父>/<子>`），
        # 而注册表里只登记**顶层**那条（一个 harness 子进程 = 一条 binding）。
        # 于是每一个子节点 run 都通不过下面那道 `binding.run_id == run.id`，
        # 全被判成孤儿 —— 再加上回收器，正在干活的 curator 被 SIGTERM 掉：
        #
        #     01:28:58 run_d11394c2…/_orchestrator->_curator@d1 | pid 26592 terminated
        #
        # 子节点的死活取决于**父 run**：父还有进程，子就还活着。
        # 「顶层 run」和「子节点 run」是两种东西，判活的问题不一样。
        if run.parent_run_id:
            parent_binding = harness_session_manager.live_binding(
                run.project_id, run.session_id
            )
            if parent_binding and parent_binding.run_id == run.parent_run_id:
                continue
        # `live_binding` 而不是 `paused_binding`：这里问的是"还有没有活体
        # 进程"，不是"停下来等人了吗"。用后者会把正在干活的 running run
        # 判成尸体 —— 那正是这个函数没法在启动之外的时刻调用的原因。
        binding = harness_session_manager.live_binding(run.project_id, run.session_id)
        if binding and binding.run_id == run.id:
            continue
        # ── D10 活动租约：注册表的空缺不是死亡证明 ──────────────────────────
        #
        # 注册表是进程内缓存，分不清"worker 死了"和"worker 刚起来还没登记"。
        # 显式运行时对账也可能撞上 spawn 窗口。缺了租约判据会把刚出生的 run 判死 ——
        # 2026-08-24 实测：attempt 创建后 **100ms** 被这里盖 stale_unknown，
        # 毒素潜伏 33 分钟，在用户答复 pause 时发作成"永久拒答"（2026-08-21
        # 那次 9 秒判死是同一个竞态，当时只把 run.status 的盖章改成了见证，
        # attempt 的盖章原样留下 —— 改造只做一半）。
        #
        # 租约是跨进程的事实：attempt 随 `run.started` 事件出生时就有租约，
        # worker 每产出一步真实进展就续一次。租约没过期 = 它刚刚还在动（或刚
        # 出生）—— 那不是"无主"，连"不知道"都不是。只有 `unknown` 才可标。
        # 真死掉的 worker 最多再等一个租约周期（180s）被下一次扫到 —— 晚标
        # 一个周期的代价是恢复入口晚开三分钟，误标一个新生儿的代价是整条
        # 研究卡死。
        _latest_attempt = await db.scalar(
            select(RunAttempt)
            .where(
                RunAttempt.tenant_id == run.tenant_id,
                RunAttempt.run_id == run.id,
            )
            .order_by(RunAttempt.attempt_no.desc())
            .limit(1)
        )
        _now = datetime.now(UTC)
        if _liveness.activity(
            run, attempt=_latest_attempt, now=_now, has_live_binding=False
        ) != "unknown":
            continue
        if _latest_attempt is None:
            # run 行已建、第一条事件还没到 —— attempt 和租约都还不存在。这个
            # 窗口里"注册表没有它"同样证明不了任何事，按出生宽限放过：满一个
            # 租约周期还没有任何 attempt，才轮到"无主"的解释。
            _created = run.created_at
            if _created is not None:
                if _created.tzinfo is None:
                    _created = _created.replace(tzinfo=UTC)
                if (_now - _created).total_seconds() < _liveness.ACTIVITY_LEASE_SECONDS:
                    continue
        if reap_workers:
            # A repeated observation must not advance updated_at or reap
            # the session process again. A new attempt or failed cleanup
            # still needs reconciliation.
            observation = {
                "attempt": _latest_attempt.id if _latest_attempt else None,
                "status": run.status,
            }
            open_attempt = _latest_attempt is not None and _latest_attempt.status in (
                AttemptStatus.RUNNING, AttemptStatus.RELEASED,
            )
            if (
                summary.get("reconciledOnRestart") == observation
                and not summary.get("staleReapError")
                and not open_attempt
            ):
                continue
            from app.services.restart_resume import worker_presence

            from app.services.session_event_log import registry_row

            path = _session_lock_path(run.project_id, run.session_id)
            row = registry_row(path) if path is not None else {}
            if (row.get("control_socket") and int(row.get("protocol_version") or 0) >= 2
                    and worker_presence(run.project_id, run.session_id) == "live"):
                continue  # an unconnectable modern worker is not an orphan
        previous_status = run.status
        # ── D11：见证，不判决 ────────────────────────────────────────────
        #
        # 这里曾经直接写 `run.status = STALE_UNKNOWN`。判据是"注册表里没有它的
        # 活 binding"，而注册表是进程内缓存 —— 它分不清"worker 死了"和"worker
        # 刚起来还没登记"。2026-08-21 现场：一条正在正常推进的 run 在开跑 9 秒时
        # 被这么判死，UI 显示「这一轮没跑完」并停止轮询五分钟，而它的子节点
        # hypothesis→_reviewer→observation 一路跑完了。
        #
        # 判决错了，事实字段已经被污染，下游也已经按它行动过。所以判决不落盘：
        # 落盘的只有**见证**（"某时刻观察到注册表里没有它"，这件事永远为真），
        # "所以它没了吗"由 `run_liveness.runtime_lost` 每次被问到时现算。
        run.summary = {
            **_liveness.witness(run, reason="app_server_restart",
                                detected_at=datetime.now(UTC).isoformat()),
            "staleReason": "app_server_restart",
            # 如实记下它死之前是什么状态 —— "running 时失联"和"等人时失联"
            # 对使用者是不同的信息（前者可能有半截产物要看）。
            "staleFromStatus": previous_status,
            # 这里曾经写 `resumable: False` —— 一个关于**未来**的存储判决
            # （"这个 pause 续不上了"）。它被答复闸当权威读，而它可能错
            # （2026-08-24：误判的 attempt 让它把一个活着的 pause 说成不可续，
            # 用户被无限拒答）。"能不能续"由现场回答：binding 在不在、租约
            # 新不新鲜 —— 现算，不落盘。见证（staleReason/runtimeWitness）
            # 留下，它陈述的是"某时刻观察到"，永远为真。
        }
        attempts = list(
            (
                await db.execute(
                    select(RunAttempt).where(
                        RunAttempt.tenant_id == run.tenant_id,
                        RunAttempt.run_id == run.id,
                        RunAttempt.status.in_(
                            [AttemptStatus.RUNNING.value, AttemptStatus.RELEASED.value]
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )
        for attempt in attempts:
            attempt.status = AttemptStatus.STALE_UNKNOWN
            attempt.exit_reason = "app_server_restart"
            attempt.ended_at = datetime.now(UTC)
        # 判成"无主"之后要把它变成真的：光改一行状态，那个进程还活着、还攥着
        # 这个 session 的 flock，下一个请求会撞 `project session is already
        # running` —— 而库里明明写着 failed。见 `reap_orphaned_session_worker`。
        #
        # 但**只在判断成立的地方杀**：这个函数有 4 个调用点，只有启动那一处
        # 具备"注册表为空 ⇒ 全都无主"的性质。别处（登出、会话恢复、
        # `assert_conversation_runtime_available`）注册表里本就有活的东西，
        # 「不在注册表里」不等于「无主」。
        #
        # 2026-08-12 实测：`assert_conversation_runtime_available` 调它时不带
        # 任何过滤、扫全表，把**正在干活**的 curator 子进程杀了。记账错了还能
        # 改回来，杀进程改不回来 —— 这两件事该有不同的门槛。
        # 一条回收不了（锁文件所在目录 stat 都拒绝访问 —— lujy 10-15 现场）不许拦住其余
        # 孤儿：那一条记在自己的 summary 上，循环继续（RFC_WORKER_START_IS_NOT_A_GATE §3.5）。
        # 此前第一条 PermissionError 就让整个函数 abort，六次启动六次「Could not reconcile」，
        # 别的孤儿一个都没标。
        reaped = None
        if reap_workers:
            run.summary = {**run.summary, "reconciledOnRestart": observation}
            run.summary.pop("staleReapError", None)
            try:
                reaped = reap_orphaned_session_worker(run.project_id, run.session_id)
            except Exception as exc:  # noqa: BLE001 — 环境故障是观察，不是退出
                logger.warning(
                    "cannot reap the worker of orphaned run %s (%s/%s): %s",
                    run.id, run.project_id, run.session_id, exc,
                )
                run.summary = {**run.summary, "staleReapError": f"{type(exc).__name__}: {exc}"[:500]}
        if reaped:
            run.summary = {**run.summary, "staleReapedWorker": reaped}
        changed += 1
    if changed:
        await db.flush()
    return changed


def _control_address(project_id: str, session_id: str) -> str | None:
    """这个 session 的命令面地址（**带 scheme**）。关掉开关 / 契约拿不到 → None（走 stdio）。

    规则只有一份（`core.worker_addressing`，经既定的 harness_contract 桥）——
    抄一份就会分叉，而分叉时两边都不报错：一边往 A 绑、一边往 B 连，连不上
    就当"worker 没起来"。unix 走绝对路径（两边同一条规则各自算得出来）、Windows
    走 `tcp:127.0.0.1:0`（内核挑端口）。

    地址由后端定下来交给 worker（unix 按身份算路径，tcp 先问内核要一个空闲端口），
    所以 spawn 它的后端不必先问一句才知道往哪里连；连上之后核对 spawn token，因为
    同一个地址上一代也绑过。注册表行的 `control_socket` 答的是另一个问题：**没有**
    spawn 过它的新后端怎么接回来。

    拿不到契约不是致命错：退回 stdio 老路，会话照常起得来。
    """
    if not settings.harness_control_socket:
        return None
    from app.services.harness_contract import (
        HarnessContractUnavailable,
        worker_addressing,
    )

    try:
        module = worker_addressing()
    except HarnessContractUnavailable:
        return None
    # **必须绝对**：这个路径经环境变量交给 worker，而 worker 的 cwd 是 harness
    # 根、App Server 的 cwd 是 platform/backend —— 同一个相对路径在两个进程里
    # 指向两个不同的文件。实测（2026-08-19 node20）：worker 在
    # `<harness根>/data/harness_sockets/` 绑上了，后端在
    # `<harness根>/platform/backend/data/harness_sockets/` 找，连不上 → 回退
    # 管道 → 而 worker 只读 socket → **死锁**，新会话永远停在"正在启动"。
    #
    # 症状里最坏的一点是它不报错：两边各自都"成功"了。
    root = data_root("sockets").resolve()
    return module.control_address(root, project_id, session_id)


#: 一个 session 的运行时目录里有哪些文件。**规则的正主在 `core.worker_activity`**
#: （worker 那边真正建这些文件的地方）；这里是 App Server 侧的副本。
#:
#: 为什么不直接调契约模块：它要 import 一个真实的 harness checkout，而
#: `_session_lock_path` 是回收/接回路径上最基础的一步。把"算得出这个文件名"
#: 挂到"harness 根现在可读吗"上面，等于让一次配置抖动静默关掉整条回收链
#: （实测：契约模块的 lru_cache 被另一个用例污染之后，四条回收测试全灭，
#: 而症状是"什么都没发生"）。判据不许依赖运行环境。
#:
#: 两份副本的绑定靠 `test_both_sides_agree_on_the_runtime_layout` —— 写岔了
#: 当场红，而不是等到某天一个正在跑几小时研究的 worker 找不到自己的锁。
_RUNTIME_DIR_TEMPLATE = "orchestrator__{project_id}__session__{session_id}"
_LOCK_FILENAME = ".chat.lock"
_ACTIVITY_FILENAME = "activity.json"


def _session_runtime_dir(project_id: str, session_id: str) -> Path | None:
    """这个 session 的运行时目录 —— 锁、活动、事件三个文件的共同家。"""
    from app.services.project_repository import get_project_repository

    try:
        repository = get_project_repository()
        if not repository.session_path(project_id, session_id).is_dir():
            return None
        runs = repository.session_runtime_path(project_id, session_id)
    except Exception:  # 仓库还没初始化 —— 那就不可能有 worker 在跑
        return None
    return runs / _RUNTIME_DIR_TEMPLATE.format(project_id=project_id, session_id=session_id)


def _session_lock_path(project_id: str, session_id: str) -> Path | None:
    """这个 session 的 runtime 锁在哪 —— 与 `platform_runtime._project_lock` 同一处。"""
    runtime_dir = _session_runtime_dir(project_id, session_id)
    return None if runtime_dir is None else runtime_dir / _LOCK_FILENAME


def _session_lock_held(path: Path) -> bool | None:
    """The registry survives worker exit. Probe the existing lock without rewriting it."""
    filelock = harness_module("shared.lib.filelock")
    try:
        with path.open("r+b") as handle:
            filelock.acquire(handle, blocking=False)
            filelock.release(handle)
    except filelock.LockHeld:
        return True
    except OSError:
        return None  # No evidence of either ownership or release.
    return False


def _session_activity_path(project_id: str, session_id: str) -> Path | None:
    """worker 的活动自报文件在哪（D10）。"""
    runtime_dir = _session_runtime_dir(project_id, session_id)
    return None if runtime_dir is None else runtime_dir / _ACTIVITY_FILENAME


def read_worker_activity(project_id: str, session_id: str):
    """读一次 worker 的自报活动。没有自报 → None。

    **None 不是"它不在干活"**，是"它没说过"：老 worker 不写这个文件，而它
    可能正跑着一个几小时的研究。调用方必须据此回退到别的判据，不许把沉默
    当成空闲 —— 那正是把活人判成尸体的那一步。
    """
    from app.services.harness_contract import HarnessContractUnavailable, worker_activity

    path = _session_activity_path(project_id, session_id)
    if path is None or not path.is_file():
        return None
    try:
        # 解析规则走契约（格式只有一份定义）。这里可以依赖它：没有活动文件
        # 时本来就返回 None，契约不可用时退回同一个答案，行为一致。
        activity = worker_activity().read_activity(path)
    except (HarnessContractUnavailable, ValueError, TypeError, OverflowError):
        return None
    return activity if activity.present else None


def _process_command_line(pid: int) -> str | None:
    """这个 pid 的命令行。进程不在 / 读不到就是 None（"读不到"不等于"不是它"）。

    机制在 `shared.lib.process_control.command_line`（psutil：Linux 读 /proc、macOS 与
    Windows 各走各的系统调用，都**不依赖外部程序** —— 容器里没装 procps 曾让"确认不了
    身份"静悄悄地退化成"永远不回收"，本地绿、CI 红的经典形状）。
    """
    return harness_module("shared.lib.process_control").command_line(pid)


def _process_is_a_runtime_worker(pid: int) -> bool:
    """确认这个 pid 真是我们的 worker —— pid 会被系统回收再分配。

    不确认就杀 = 拿一个陈旧的数字去杀一个无辜进程。判据是命令行里同时有
    `platform_runtime` 和 `--serve`，两者都对不上就当它不是。
    """
    command = _process_command_line(pid)
    return bool(command) and "platform_runtime" in command and "--serve" in command


class NotOurWorker(RuntimeError):
    """握着会话锁的进程不是本应用派出的（派活账本对不上）。不杀，说清楚。"""


def reap_orphaned_session_worker(project_id: str, session_id: str) -> str | None:
    """回收还攥着这个 session 的 runtime 进程。回收了就返回一句说明。

    ## 为什么需要（2026-08-11 实测）

    重启 App Server 时对在途请求发 SIGTERM，uvicorn 的优雅关闭**先关监听
    socket、再等在途请求结束**。而那个在途请求正等着 harness worker，于是：

        老 App Server 永不退出 → worker 的 stdin 永不 EOF
          → worker 永不 close() → session 的 flock 永不释放

    新 App Server 起来能绑端口（老的已放开监听），把那条 run 标成
    `stale_unknown` —— 但那只是**账面**上的判决。现场那个 worker 活了 2 小时
    37 分，用户重发消息只得到一句 `project session is already running`。

    「这个 session 忙不忙」于是有了两个真相源：库里的 run 状态，和 worker 进程
    里的 flock。两边分叉时**谁都不报错**，要等下一个请求才炸。

    这个函数让判决落地：既然本函数只在"注册表里没有它"时被调用，那个进程按
    定义就没有任何活着的 App Server 能指挥它 —— 它收不到命令，也交付不了结果。
    """
    import signal
    import time

    # 锁在哪都算不出来（run 目录 stat 拒绝访问，lujy 10-15 现场）：这里**让它抛** ——
    # 调用方 `mark_orphaned_harness_runs` 逐条接住、记进那条 run 的 `staleReapError`、继续。
    # 返回值的契约是「回收了就返回一句说明」，把「读不到」塞进返回值会被记成「已回收」。
    lock_path = _session_lock_path(project_id, session_id)
    if lock_path is None or not lock_path.is_file():
        return None
    try:
        record = json.loads(lock_path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return None
    pid = record.get("pid") if isinstance(record, dict) else None
    if not isinstance(pid, int) or pid <= 1 or pid == os.getpid():
        return None
    if not _process_is_a_runtime_worker(pid):
        # 进程已经没了（锁本来就自动释放了），或者这个号被别人用了。
        return None
    # Another session's worker can reuse this PID too. A matching ledger entry
    # describes the original spawn and cannot turn a released lock into ownership.
    if _session_lock_held(lock_path) is not True:
        return None
    # 认亲（窄单 D #1219）：命令行像 worker 不等于是我们派的。对不上就不杀 —— 抛出来，
    # 调用方把这句原因记进那条 run 的 staleReapError，循环继续。
    from app.services.spawn_ledger import recognise

    verdict, reason = recognise(project_id, session_id, record)
    if verdict == "not_ours":
        raise NotOurWorker(f"pid {pid} 还握着这个会话的锁，但{reason}；没有杀它")
    if verdict == "unknown":
        logger.warning("reaping pid %s for %s/%s without confirming it is ours: %s",
                       pid, project_id, session_id, reason)

    process_control = harness_module("shared.lib.process_control")
    if not process_control.terminate(pid):
        return None
    # 等它退出，**不是**等它存盘 —— worker 没有 SIGTERM handler，Python 默认
    # 直接终止，finally / atexit 都不跑（2026-08-19 实测确认）。这两秒只是
    # "先礼后兵"：给一个可能正在写文件的进程把当前那次原子写做完的机会，
    # 然后再 SIGKILL。
    #
    # 那为什么不加 handler：**工作不是靠退出时保存的**。agent_loop 每个 turn
    # 末就写 messages_checkpoint.json，而会话恢复（conversation_store.
    # load_conversation）取两份里更新的那份 —— 实测一个被 kill 的会话恢复到
    # 39 条消息（走 checkpoint），而不是 conversation.json 里那 19 条。
    # 所以任何死法（SIGKILL / OOM / 断电）损失的都只是**当前 turn 内**尚未
    # 落到 checkpoint 的那一小段。再加一个只覆盖优雅信号的 handler，是给
    # 已经被兜住的问题加第二层机制。
    for _ in range(20):
        time.sleep(0.1)
        if not _process_is_a_runtime_worker(pid):
            return f"pid {pid} terminated"
    process_control.kill(pid)
    return f"pid {pid} killed after refusing SIGTERM"


async def assert_conversation_runtime_available(
    db: AsyncSession,
    *,
    project_id: str,
    conversation_id: str,
    user_id: str,
) -> None:
    """Fail with a recoverable conflict when a live pause was lost."""
    from app.services.project_repository import get_project_repository
    repository = get_project_repository()
    if (repository.project_path(project_id) / ".git").exists():
        catalogue = repository.workspace_catalogue(project_id)
        data = catalogue.read()
        if (data and not catalogue.pending(data, conversation_id)
                and catalogue.workspace(conversation_id)["id"] == "primary" and data["migration"]["conflicts"]):
            from fastapi import HTTPException
            from app.services.say import say
            from app.services.user_interface import language_for
            viewer = await db.get(User, user_id)
            raise HTTPException(status_code=409, detail={
                "code": "research_workspace_conflict",
                "message": say({"zh": "旧研究版本存在分歧。请在研究工作区选择完整保留的版本继续；原始文件和证据链均已保留。", "en": "Preserved research versions differ. Select a complete preserved workspace to continue; all original files and evidence are retained."}, language_for(viewer)),
                "paths": [conflict["path"] for conflict in data["migration"]["conflicts"]],
            })
    from app.services.sessions import lost_session_pause

    recovery = await lost_session_pause(db, project_id=project_id, session_id=conversation_id)
    if recovery:
        raise HarnessSessionStaleError(
            "The worker that owned the pending question is unavailable",
            details={"pauseRecovery": recovery},
        )
