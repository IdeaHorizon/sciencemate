"""Python execution and run-local dependencies behind the mandatory OS wall."""
from __future__ import annotations

import json
import hashlib
import os
import shutil

from uuid import uuid4
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from core.state import State
from core.tool_registry import ToolDefinition, register_tool
from shared.lib.cancellable_subprocess import spawn_and_wait, the_interpreter_for_model_code


_trusted_scope: ContextVar[dict | None] = ContextVar("python_execution_scope", default=None)


def _unconfirmed_process(stderr, phase):
    from shared.lib.cancellable_subprocess import process_tree_receipt
    return {"status": "unknown", "outcome": "unknown", "do_not_resubmit": True,
            "execution_outcome": "unconfirmed", "safe_to_retry": False,
            "process_tree_receipt": process_tree_receipt(stderr),
            "error": f"Python {phase} process cleanup is unconfirmed"}


@contextmanager
def execution_scope(state: State, *, writable_roots, readonly_roots=()):
    """Trusted adapters may narrow execution; model JSON cannot set this context."""
    from core.sandbox import model_tool_wall, model_path_is_writable, parse_manifest

    wall = model_tool_wall(state)
    writable = [Path(path).resolve() for path in writable_roots]
    readonly = [Path(path).resolve() for path in readonly_roots]
    write_authority = [Path(path).resolve() for path in wall.writable_roots]
    read_authority = [*write_authority, *[Path(path).resolve() for path in wall.readonly_roots]]
    manifest = getattr(state, "sandbox_manifest", None)
    if isinstance(manifest, dict):
        read_authority.extend(Path(path).resolve() for path, _ in parse_manifest(manifest).mounts)
    if any(not model_path_is_writable(state, path) for path in writable):
        raise ValueError("An execution adapter cannot enlarge the run's writable scope")
    if any(not any(path.is_relative_to(root) for root in read_authority) for path in readonly):
        raise ValueError("An execution adapter cannot add an unbound read source")
    token = _trusted_scope.set({"run_id": state.run_id, "writable": writable,
                                "readonly": list(dict.fromkeys([*wall.readonly_roots, *readonly]))})
    try:
        yield
    finally:
        _trusted_scope.reset(token)


def _runtime_path(path: Path) -> str:
    from core.execution_target import current
    if current().kind == "wsl":
        from core.isolation import target_paths
        return target_paths().to_linux(path)
    return str(path)


def _python_binding(dependency_root: Path, interpreter=None, pythonpath=None):
    from core.execution_target import current
    interpreter = interpreter or ("python3" if current().kind == "wsl"
                                  else the_interpreter_for_model_code())
    paths = ([_runtime_path(dependency_root)] if dependency_root.exists() else [])
    if pythonpath:
        paths.append(pythonpath)
    separator = ":" if current().kind == "wsl" else os.pathsep
    return interpreter, ({"PYTHONPATH": separator.join(paths)} if paths else {})


def _invalid_requirements(requirements):
    from packaging.requirements import InvalidRequirement, Requirement
    invalid = []
    if not isinstance(requirements, list):
        return [repr(requirements)[:120]]
    for item in requirements:
        if not isinstance(item, str) or not item.strip() or item.lstrip().startswith("-") or "\x00" in item:
            invalid.append(str(item)[:120])
            continue
        try:
            parsed = Requirement(item)
        except InvalidRequirement:
            invalid.append(item[:120])
            continue
        if parsed.url is not None:
            invalid.append(item[:120])
    return invalid


async def _probe_python_environment(
    requirements: list[str], state: State, dependency_root: Path, *, timeout: int,
    interpreter=None, pythonpath=None,
) -> dict:
    """Observe declared distributions in the interpreter and path that will run.

    Distribution metadata does not prove imports or native-library health. The
    actual payload retains those errors; a probe failure never becomes a claim
    that every requested package is missing.
    """

    probe = (
        "import json,sys\n"
        "from importlib.metadata import distributions\n"
        "from packaging.requirements import Requirement, InvalidRequirement\n"
        "from packaging.utils import canonicalize_name\n"
        "have={}\n"
        "for d in distributions():\n"
        "    n=(d.metadata or {}).get('Name'); v=getattr(d,'version',None)\n"
        "    if n and v: have.setdefault(canonicalize_name(n), v)\n"
        "miss=[]; observed=[]\n"
        f"for item in {requirements!r}:\n"
        "    try: r=Requirement(item)\n"
        "    except InvalidRequirement: miss.append(item); continue\n"
        "    if r.marker is not None and not r.marker.evaluate(): continue\n"
        "    got=have.get(canonicalize_name(r.name))\n"
        "    if got is None or not r.specifier.contains(got, prereleases=True):\n"
        "        miss.append(item)\n"
        "    observed.append({'name': canonicalize_name(r.name), 'version': got})\n"
        "print(json.dumps({'missing': miss, 'observed_distributions': observed,\n"
        "                  'interpreter': sys.executable, 'python_version': sys.version.split()[0]}))\n"
    )
    try:
        from core.project_workspace import working_directory
        from core.sandbox import limits_for_profile, model_tool_wall

        workspace = working_directory(state)
        workspace.mkdir(parents=True, exist_ok=True)
        wall = model_tool_wall(state)
        scope = _trusted_scope.get()
        writable, readonly = (
            (scope["writable"], scope["readonly"])
            if scope is not None and scope["run_id"] == state.run_id and not wall.ephemeral
            else (wall.writable_roots, wall.readonly_roots)
        )
        interpreter, environment = _python_binding(dependency_root, interpreter, pythonpath)
        status, rc, out_b, err_b = await spawn_and_wait(
            interpreter, "-c", probe, state=state,
            timeout=min(timeout, 60),
            cwd=str(workspace), writable_roots=writable, readonly_roots=readonly,
            sandbox_ephemeral=wall.ephemeral,
            sandbox_limits=limits_for_profile(None, walltime_seconds=min(timeout, 60)),
            sandbox_environment=environment or None,
        )
        if status == "unknown":
            return {**_unconfirmed_process(err_b, "dependency probe"),
                    "probe_error": err_b.decode("utf-8", errors="replace")[-1500:]}
        if status != "done" or rc != 0:
            return {"status": "cancelled" if status == "cancelled" else "error",
                    "error": "Python dependency probe did not complete",
                    "probe_status": status, "returncode": rc,
                    "probe_error": err_b.decode("utf-8", errors="replace")[-1200:]}
        result = json.loads(out_b.decode("utf-8", errors="replace").strip().splitlines()[-1])
        if (not isinstance(result, dict) or not isinstance(result.get("missing"), list)
                or not all(isinstance(item, str) for item in result["missing"])
                or not isinstance(result.get("observed_distributions"), list)):
            raise ValueError("invalid dependency probe response")
        return {"status": "success", **result}
    except Exception as exc:
        return {"status": "error", "error": "Python dependency probe failed",
                "probe_error": f"{type(exc).__name__}: {exc}"[:1200]}


async def _unsatisfied_in_sandbox(
    requirements: list[str], state: State, dependency_root: Path, *, timeout: int
) -> list[str]:
    """Compatibility reader; ordinary execution consumes the precise probe."""
    probe = await _probe_python_environment(requirements, state, dependency_root, timeout=timeout)
    return probe["missing"] if probe["status"] == "success" else list(requirements)


async def _install_requirements(requirements: list[str], state: State, target: Path,
                                *, interpreter=None, constraints=None) -> dict | None:
    """Install run-local dependencies without ever mutating the trusted image."""
    invalid = _invalid_requirements(requirements)
    if invalid:
        return {"status": "error", "error": "requirements 只能包含包名/版本约束，不能传 pip 参数、URL 或本地路径",
                "invalid": [str(item)[:120] for item in invalid]}

    target.mkdir(parents=True, exist_ok=True)
    interpreter, _ = _python_binding(target, interpreter)
    from core.sandbox import SandboxLimits

    install_limits = SandboxLimits(
        memory_bytes=2 * 1024**3,
        cpus=2,
        pids=64,
        walltime_seconds=300,
        storage_bytes=2 * 1024**3,
        output_bytes=4 * 1024**2,
    )
    # Keep the transient wheelhouse inside the run's already-frozen mount.
    # The networked downloader still sees only this empty directory; the
    # subsequent offline install can read it without widening the Attempt.
    from shared.lib.private_files import mkdir_private
    wheelhouse = target.parent.resolve() / f"harness-wheelhouse-{uuid4().hex}"
    mkdir_private(wheelhouse, exist_ok=False)
    status = "spawn_failed"
    try:
        constraint_args = []
        if constraints:
            from packaging.requirements import Requirement
            # Preserve already satisfied declarations as solver constraints,
            # without asking pip to reinstall them as direct requirements.
            lines = []
            for raw in constraints:
                requirement = Requirement(raw)
                lines.append(requirement.name + str(requirement.specifier)
                             + (f"; {requirement.marker}" if requirement.marker else ""))
            constraint_file = wheelhouse / "declared-constraints.txt"
            constraint_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
            constraint_args = ["--constraint", _runtime_path(constraint_file)]
        # The only networked sandbox sees an empty wheelhouse.  It cannot read
        # project/run data, so a compromised package index has nothing to
        # exfiltrate.  Only binary wheels are accepted; no source build hooks.
        status, rc, _, stderr_b = await spawn_and_wait(
            interpreter, "-m", "pip", "download", "--quiet", "--no-cache-dir",
            "--index-url", "https://pypi.org/simple", "--only-binary=:all:",
            "--dest", _runtime_path(wheelhouse), *constraint_args, *requirements,
            state=state,
            timeout=300,
            cwd=str(wheelhouse),
            writable_roots=[wheelhouse],
            readonly_roots=[],
            sandbox_limits=install_limits,
            network_access=True,
        )
        stderr = stderr_b.decode("utf-8", errors="replace")
        if status == "done" and rc == 0:
            status, rc, _, stderr_b = await spawn_and_wait(
                interpreter, "-m", "pip", "install", "--quiet", "--upgrade",
                "--no-index", "--find-links", _runtime_path(wheelhouse),
                "--target", _runtime_path(target), *constraint_args, *requirements,
                state=state,
                timeout=300,
                cwd=str(target),
                writable_roots=[target],
                readonly_roots=[wheelhouse],
                sandbox_limits=install_limits,
                network_access=False,
            )
            stderr = stderr_b.decode("utf-8", errors="replace")
    finally:
        if status != "unknown":
            shutil.rmtree(wheelhouse, ignore_errors=True)
    if status == "unknown":
        return {**_unconfirmed_process(stderr, "dependency installer"),
                "installer_error": stderr[-1500:], "missing": requirements,
                "staging_path": str(wheelhouse)}
    if status == "timeout":
        return {"status": "error", "error": "依赖安装超过 5 分钟", "missing": requirements}
    if status == "cancelled":
        return {"status": "cancelled", "error": "依赖环境准备已取消", "missing": requirements}
    if status == "spawn_failed":
        return {"status": "error", "error": f"沙盒装包器启动失败：{stderr[:500]}",
                "missing": requirements}
    if rc == 0:
        return None
    return {
        "status": "error",
        "error": f"装不上这些依赖：{', '.join(requirements)}。",
        "missing": requirements,
        "installer_error": stderr[-1200:],
    }


def run_package_directory(state: State) -> Path:
    return Path(state.root) / ".harness" / "python-packages"


async def prepare_python_environment(
    state: State, requirements: list[str] | None = None, *, timeout: int = 300,
    interpreter: str | None = None, pythonpath: str | None = None,
) -> dict:
    """Runtime-owned environment preparation reused by ordinary Python adapters.

    No model-supplied environment record or cached success grants availability.
    On recovery the same run-local files are probed again before any install.
    The optional interpreter/path arguments belong to trusted adapters, which
    must use this same binding for their subsequent execution.
    """
    requested = [] if requirements is None else requirements
    dependency_root = run_package_directory(state)
    environment = {"status": "unavailable", "dependency_root": str(dependency_root),
                   "requirements": requested,
                   "verification": "declared_distribution_versions" if requested else "not_requested",
                   "runtime_ref_kind": "binding_and_declared_distributions" if requested else "binding_only"}
    invalid = _invalid_requirements(requested)
    if invalid:
        return {"status": "error", "error": "requirements 只能包含包名/版本约束，不能传 pip 参数、URL 或本地路径",
                "invalid": invalid, "environment": environment}
    if dependency_root.resolve(strict=False) != Path(state.root).resolve() / ".harness" / "python-packages":
        return {"status": "error", "reason": "dependency_root_unavailable",
                "error": "The run-local dependency directory redirects outside its runtime allocation.",
                "environment": environment}
    interpreter, execution_env = _python_binding(dependency_root, interpreter, pythonpath)
    probe = {"status": "success", "missing": [], "observed_distributions": []}
    if requested:
        probe = await _probe_python_environment(requested, state, dependency_root, timeout=timeout,
                                                interpreter=interpreter, pythonpath=pythonpath)
    if probe["status"] != "success":
        return {**probe, "environment": environment}
    missing = probe["missing"]
    if missing:
        from core.sandbox import model_tool_wall
        if model_tool_wall(state).ephemeral:
            return {"status": "error", "error": "只读探查不能安装缺失的依赖；已满足的依赖可直接使用。",
                    "reason": "dependency_install_not_authorized", "missing": missing,
                    "read_only_shell": True, "write_boundary": "none", "code_executed": False,
                    "environment": {**environment, "observed_distributions": probe["observed_distributions"]}}
        try:
            failure = await _install_requirements(missing, state, dependency_root,
                                                   interpreter=interpreter, constraints=requested)
        except Exception as exc:
            failure = {"status": "error", "error": "Run-local Python dependency installation failed",
                       "installer_error": f"{type(exc).__name__}: {exc}"[:1200], "missing": missing}
        if failure is not None:
            return {**failure, "environment": {**environment, "observed_distributions": probe["observed_distributions"]}}
        probe = await _probe_python_environment(requested, state, dependency_root, timeout=timeout,
                                                interpreter=interpreter, pythonpath=pythonpath)
        if probe["status"] != "success":
            return {**probe, "environment": environment}
        if probe["missing"]:
            return {"status": "error", "error": "依赖安装结束后，实际执行环境仍不满足声明的版本。",
                    "missing": probe["missing"], "environment": {**environment,
                    "observed_distributions": probe["observed_distributions"]}}
        interpreter, execution_env = _python_binding(dependency_root, interpreter, pythonpath)
    environment.update({"status": "installed", "interpreter": probe.get("interpreter", interpreter),
                        "python_version": probe.get("python_version"),
                        "pythonpath": execution_env.get("PYTHONPATH", ""),
                        "observed_distributions": probe["observed_distributions"]})
    environment["runtime_ref"] = "python:" + hashlib.sha256(json.dumps(
        environment, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {"status": "success", "interpreter": interpreter,
            "sandbox_environment": execution_env, "environment": environment}


_MPL_HINT = ("matplotlib", "pyplot", "plt.", "pylab", "seaborn", "sns.")


def _with_matplotlib_font_preamble(code: str) -> str:
    """代码用到 matplotlib 时，前置设好 CJK 字体栈；否则原样返回。

    ## 根因（E2E v27/v28/v29）

    模型自己写 `execute_python` 脚本画图，用的是 matplotlib 默认字体 `DejaVu Sans`
    —— 它**没有 CJK 字形**，中文标题/轴标签全渲染成方块（v27/v28 实测）。
    postprocess 自己的画图工具（render.py / v2/rendering.py）会先设
    `rcParams["font.sans-serif"] = sans_stack()`，但模型手写脚本不走那条路。

    v29 里模型靠**每轮跑一段字体搜索脚本自愈**才把中文画对 —— 但那不跨 run、
    每次重来，还触发了高危审批（subprocess 找字体）。把默认应用挪到环境层：
    任何用到 matplotlib 的脚本自动拿到 CJK 栈，不必自愈。

    做法：只在代码提到 matplotlib 时前置（不强制非画图代码 import matplotlib、不
    拖慢它们）；设的是**默认**，用户代码后面自己设 font 会覆盖（尊重显式选择）。
    字体名单取 `fonts.PREFERRED_ORDER`（单一真相源），matplotlib 自动选中本机装了
    的第一个；一个都没装（Linux 未装 CJK 字体）就落到 DejaVu —— 那是字体**安装**
    问题，与本注入正交（部署机需 `fonts-noto-cjk`）。
    """
    if not any(h in code for h in _MPL_HINT):
        return code
    try:
        from nodes.postprocess.fonts import LATIN_FALLBACK, PREFERRED_ORDER
        families = [*PREFERRED_ORDER, LATIN_FALLBACK]
    except Exception:
        # fonts.py 读不到时的自足兜底（保序、含拉丁兜底）。
        families = ["Noto Sans CJK SC", "Source Han Sans SC", "WenQuanYi Zen Hei",
                    "PingFang SC", "Microsoft YaHei", "SimHei", "Arial Unicode MS",
                    "DejaVu Sans"]
    preamble = (
        "try:\n"
        "    import matplotlib as _hf_mpl\n"
        "    _hf_mpl.use('Agg')\n"
        "    import matplotlib.pyplot as _hf_plt\n"
        f"    _hf_plt.rcParams['font.sans-serif'] = {families!r}\n"
        "    _hf_plt.rcParams['axes.unicode_minus'] = False\n"
        "except Exception:\n"
        "    pass\n"
    )
    from core.python_source import prepend
    return prepend(code, preamble)


import re as _re

# matplotlib 缺字形时打的两种话：
#   "Glyph 20013 (\N{CJK UNIFIED IDEOGRAPH-4E2D}) missing from font(s) DejaVu Sans."
#   "findfont: Font family 'X' not found."
_MISSING_GLYPH_RE = _re.compile(
    r"Glyph\s+\d+\b[^\n]*missing from (?:current )?font", _re.IGNORECASE)
_FINDFONT_FALLBACK_RE = _re.compile(
    r"findfont:[^\n]*(?:not found|Falling back)", _re.IGNORECASE)


def _missing_glyph_summary(output: str) -> str | None:
    """输出里有没有豆腐块信号；有则给一句醒目、可操作的告警，否则 None。

    只看信号存在与否 + 数一下条数，不逐条堆（一张中文图能刷几百条同样的行）。
    """
    if not output:
        return None
    n_glyph = len(_MISSING_GLYPH_RE.findall(output))
    findfont = bool(_FINDFONT_FALLBACK_RE.search(output))
    if not n_glyph and not findfont:
        return None
    bits = []
    if n_glyph:
        bits.append(f"matplotlib 报了 {n_glyph} 处缺字形（Glyph … missing from font）")
    if findfont:
        bits.append("有 findfont 回退（点名的字体没找到）")
    return (
        "⚠️ 图里可能有豆腐块（方块字）：" + "；".join(bits) + "。"
        "多半是中文/特殊字符用了没有对应字形的字体。"
        "改法：画图前设 `plt.rcParams['font.sans-serif']` 到一个含 CJK 字形的字体"
        "（如 Noto Sans CJK SC / PingFang SC）、`plt.rcParams['axes.unicode_minus']=False`；"
        "本机没有任何 CJK 字体时联系平台装 fonts-noto-cjk。"
        "**别把带豆腐块的图交进论文** —— 先确认渲染正常再往下走。"
    )


async def _execute_python(
    state: State,
    code: str,
    timeout: int = 300,
    cwd: str | None = None,
    requirements: list[str] | None = None,
    **internal: Any,
) -> dict:
    resource_profile = internal.pop("resource_profile", None)
    # code 非空这一处**保留在函数体**而不搬进 schema：本函数被
    # nodes/experiment/tools/safe_bash._safe_execute_python 直调转发模型给的
    # code（不经 execute_python 的 parameters_schema），共享检查只能留在这里一份。
    if not code or not code.strip():
        return {"status": "error", "error": "code 不能为空"}

    # The ordinary executor already owns a mandatory OS execution boundary.
    # Code syntax does not request extra authority. Resource/remote actions
    # retain their typed approval path; local code does not create a human gate.
    from core import tool_errors as _errs
    from shared.lib import dangerous_commands as _dc

    from core.project_workspace import prepare_execution_directory, validate_tool_cwd

    try:
        workspace = validate_tool_cwd(state, cwd)
        if not workspace.is_dir():
            workspace = prepare_execution_directory(state, workspace)
    except Exception as exc:
        return {"status": "error", "error": str(exc)}

    # 这条命令用哪堵墙 —— 与 run_bash 同一个答案（core/sandbox.model_tool_wall）。
    # 在 cwd 建好之后问：可写根只认已经存在的目录。调度器（只读探查）的写边界
    # 为空（#1187）—— 下面装依赖那一步要先看它。
    from core.sandbox import limits_for_profile, model_tool_wall

    wall = model_tool_wall(state)

    prepared = await prepare_python_environment(state, requirements, timeout=timeout)
    if prepared["status"] != "success":
        return {**prepared, "code_executed": False}
    environment = prepared["environment"]

    # 用 matplotlib 画图时，前置一小段设好 CJK 字体栈 —— 否则中文标题/轴标签
    # 渲染成豆腐块。见下方 _with_matplotlib_font_preamble 的根因说明。
    code_to_run = _with_matplotlib_font_preamble(code)

    # 跑代码。等**进程退出**、输出落文件 —— 见 builtin.run_bash 同处注释：
    # 代码里 subprocess.Popen 起的后台进程会继承管道，接管道就永远等不到 EOF。
    # 模型代码关进写沙箱（同 run_bash）：本节点目录 + run-local + scratch 可写；
    # 调度器只剩随命令删掉的私有 scratch。只读墙不接受调用方另给的可写根 ——
    # 那两个内部参数在这里一个都不认（它们是模型实参里也能出现的名字）。
    scope = _trusted_scope.get()
    _writable, _readonly = (
        (scope["writable"], scope["readonly"])
        if scope is not None and scope["run_id"] == state.run_id and not wall.ephemeral
        else (wall.writable_roots, wall.readonly_roots)
    )
    status, rc, out_b, err_b = await spawn_and_wait(
        prepared["interpreter"], "-c", code_to_run, state=state, timeout=timeout,
        cwd=str(workspace), writable_roots=_writable, readonly_roots=_readonly,
        sandbox_ephemeral=wall.ephemeral,
        sandbox_environment=prepared["sandbox_environment"] or None,
        sandbox_limits=limits_for_profile(
            resource_profile, walltime_seconds=timeout
        ))
    out = out_b.decode("utf-8", errors="replace")
    err = err_b.decode("utf-8", errors="replace")
    if status == "unknown":
        return {**_unconfirmed_process(err, "payload"),
                "returncode": rc, "environment": environment,
                "stdout_tail": out[-3000:], "stderr_tail": err[-1500:],
                "workspace": str(workspace),
                "retry_guidance": "Inspect the runtime process scope and reconcile its owner before any retry."}
    if status == "spawn_failed":
        return {"status": "error", "error": f"启动 Python 失败：{err[:300]}", "environment": environment}
    if status == "timeout":
        result = {"status": "timeout", "timeout_s": timeout,
                  "stdout_tail": out[-3000:], "stderr_tail": err[-1500:],
                  "environment": environment,
                  "workspace": str(workspace), "safe_to_retry": False,
                  "retry_guidance": (
                      "The code may have partial writes. Inspect outputs before an explicit retry."
                  )}
        if "HARNESS_SANDBOX_LIMIT walltime" in err:
            result.update({
                "error_code": "sandbox_resource_exhausted",
                "resource": "walltime",
            })
        return result
    if status == "cancelled":
        return {
            "status": "cancelled",
            "returncode": rc,
            "stdout_tail": out[-3000:],
            "stderr_tail": err[-1500:],
            "workspace": str(workspace),
            "environment": environment,
        }

    result = {
        "status": "success" if rc == 0 else "error",
        "returncode": rc,
        "stdout_tail": out[-3000:],
        "stderr_tail": err[-1500:],
        "workspace": str(workspace),
        "environment": environment,
    }
    # 同 run_bash：envelope 里留一句给人看的失败原因，否则下游只剩
    # "Tool execution failed"（core/tool_errors.command_failure_note）。
    if rc != 0:
        result["error_code"] = _errs.COMMAND_FAILED
        result["error"] = _errs.command_failure_note(rc, result["stderr_tail"])
    if rc in {125, 126, 137, 138} and "HARNESS_SANDBOX_LIMIT" in err:
        result.update(
            {
                "error_code": "sandbox_resource_exhausted",
                "resource": {
                    125: "storage",
                    126: "output",
                    137: "memory",
                    138: "pids",
                }[int(rc)],
                "safe_to_retry": False,
                "retry_guidance": (
                    "Do not rerun automatically: inspect partial outputs first, then "
                    "explicitly resume or select a larger initial resource_profile."
                ),
            }
        )

    # 调度器的只读探查撞了写墙：说清是哪堵墙、该派谁（#1187，同 run_bash）。
    if wall.ephemeral:
        _refusal = _dc.read_only_shell_refusal(
            out, err, rc, shown=wall.readonly_roots)
        if _refusal:
            result.update(_refusal)
            if rc != 0:
                result["error_code"] = _errs.REJECTED
                result["error"] = _refusal["read_only_shell_note"]
            state.append_transcript(
                "read_only_shell_refused", tool="execute_python",
                code_preview=code[:200], os_refusal=_refusal["os_refusal"])

    # 图里有豆腐块 → 抬成醒目告警。matplotlib 渲染缺字形时**必然**往 stderr 打
    # "Glyph NNN missing from font(s)"，但它埋在一堆输出里、rc 还是 0 —— v27/v28
    # 就是这么把满屏方块的图静默交付出去的（谁都没看那行）。把它从 stderr 捞出来
    # 抬到 envelope 顶层，让写这段画图代码的 agent 当场看见、当场改，而不是等到
    # 论文里才发现。#651 已把默认 CJK 字体栈补上，这里管的是残留（某字形连 CJK
    # 字体也没有 / 部署机没装字体）。
    if state.node_type == "research" and result["status"] == "success":
        from core.research_continuation import observe_calculation
        result["calculation"] = observe_calculation(state, code, code_to_run, workspace, out_b, err_b)
    _tofu = _missing_glyph_summary(out + "\n" + err)
    if _tofu:
        result["figure_glyph_warning"] = _tofu
    return result


register_tool(
    ToolDefinition(
        name="execute_python",
        description=(
            "在强制 OS 沙盒里执行 Python 代码字符串；默认无网络，只能写本节点"
            "工作区和 scratch，运行控制记录只读，并强制资源与时间上限。"
            "SSH 连接请用 `resource(action='connect')`，远程命令用 `remote_exec` / "
            "`remote_job`；本工具的 socket 受限不能证明服务器不可达。"
            "默认 cwd 为节点工作目录，timeout=300s。"
            "同一 RunAttempt 内与 Bash 共用严格 FIFO 队列；每次解释器都是全新进程，"
            "不会继承上一条命令的 cwd、环境变量或后台进程。"
            "可选择初始 resource_profile，接近资源上限时框架自动扩容到冻结天花板；"
            "资源失败后不会盲目重跑可能已有部分写入的代码。"
            "可传 requirements=['numpy', 'pandas']；实际环境已满足时直接复用，"
            "缺项才准备 run-local 依赖；返回 installed/unavailable 与精确错误。"
            "返回 stdout / stderr 的尾部 + returncode。"
            "适合：数值计算、画图（用 matplotlib 存到 workspace）、解析数据。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "要执行的 Python 代码。"},
                "timeout": {"type": "integer", "default": 300, "minimum": 1, "maximum": 7200},
                "cwd": {"type": "string", "description": "可选：工作目录。默认节点工作目录。"},
                "resource_profile": {
                    "type": "string",
                    "enum": ["small", "standard", "large", "xlarge"],
                    "default": "standard",
                    "description": (
                        "初始容量：small=1GiB/1CPU，standard=4GiB/2CPU，"
                        "large=16GiB/4CPU，xlarge=32GiB/8CPU；随后可自动扩容。"
                    ),
                },
                "requirements": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：实际环境需满足的包名/版本约束；已有依赖直接复用，缺项自动准备 run-local 环境。",
                },
            },
            "required": ["code"],
        },
        # P6-b（2026-08-08）：raw python 对 postprocess 放行 —— 它就是出图
        # renderer（模型写 matplotlib 是训练分布内能力）。防伪造靠铸造权而非
        # 禁用 python：figure_review / figure_package 是 typed-only 铸造，
        # 控制记录与外部写范围由实际 OS 权限保护，不按代码词语审批。
        # experiment 用自己的 safe_execute_python 包装（path-role 守卫），
        # 不在这张表里。
        #
        # 2026-08-22 补 observation：它的 system_prompt 有一整节「你不做实验，
        # 但你会算」，白名单里也写着 execute_python —— 而这张表把它滤掉了，
        # 一次也没授予过。检视式取证要合并效应量、跑统计、做文本挖掘，算是本职。
        # 模态边界不靠禁用 python 守：判据是**有没有让世界产生新数据**
        # （见 docs/evidence-modalities.md §9，那里已经写着「不得自己跑出一份
        # 新数据充数」），跟工具箱无关 —— 拿 bash 一样能跑出新数据。
        # derivation（2026-08-22）：exploratory 模式要做数值实验**找猜想的形式**
        # —— 扫参数看规律、特例摸底、构造反例。这不是"产生新数据当证据"
        # （那条红线由 harness rules + 冻结门管，且 exploratory 不许勾账），
        # 是演绎开工前的探路。
        # _orchestrator（2026-08-31，wangd 拍板）：轻量计算通道。"用户随口要核
        # 个数"不该起完整节点。#1187（wangd 10-21 裁决）起它是**只读探查**：
        # 写边界为空（core/sandbox.model_tool_wall），算个数照常、结果只能打到
        # stdout；要留下东西的计算就是科学执行，派 experiment / data。
        # experiment uses its adapter for the same Core execution/environment
        # service plus actual effect receipts, rather than a raw second endpoint.
        # Writing can inspect/recompute manuscript inputs in its owned scope.
        # Reviewer recomputation retains shell_probe_only: no persistent model
        # writes, package installation or network.
        allowed_node_types=["analysis", "postprocess", "observation", "derivation", "writing", "research", "_reviewer",
                            "_orchestrator", "orchestrator"],
        internal_only=False,
        risk_level="high",         # Python 进程访问系统 = 高风险
    ),
    _execute_python,
)
