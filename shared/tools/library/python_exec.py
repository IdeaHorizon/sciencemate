"""Python execution and run-local dependencies behind the mandatory OS wall."""
from __future__ import annotations

import json
import hashlib
import os
import re
import shutil
import sys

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


def _requirements_error(requirements) -> dict | None:
    from packaging.requirements import InvalidRequirement, Requirement

    invalid, extras = [], []
    if not isinstance(requirements, list):
        return {"status": "error", "error": "requirements 需要包名或版本约束列表。",
                "invalid": [repr(requirements)[:120]]}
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
        elif parsed.extras:
            extras.append(item[:120])
    if invalid:
        return {"status": "error", "error": "requirements 只能包含包名/版本约束，不能传 pip 参数、URL 或本地路径",
                "invalid": invalid}
    if extras:
        return {"status": "error", "reason": "unsupported_requirement_extras", "invalid": extras,
                "error": "当前只检查基础发行包的版本，无法验证 extras。请分别列出基础包和额外依赖，"
                         "例如将 httpx[http2] 写成 ['httpx', 'h2']。"}
    return None


async def _probe_python_environment(
    requirements: list[str], state: State, dependency_root: Path, *, timeout: int,
    interpreter=None, pythonpath=None,
) -> dict:
    """Observe declared distributions in the interpreter and path that will run.

    Distribution metadata does not prove imports or native-library health. The
    actual payload retains those errors; a probe failure never becomes a claim
    that every requested package is missing.
    """

    # Ask the selected interpreter for metadata. Run-local paths participate in
    # the lookup, never in startup imports (e.g. a project's sitecustomize.py).
    probe = (
        "import json,os,sys\n"
        "from importlib.metadata import distributions\n"
        "from importlib.util import find_spec\n"
        "from packaging.requirements import Requirement\n"
        "from packaging.utils import canonicalize_name\n"
        "have={}\n"
        "paths=[p for p in os.environ.get('PYTHONPATH','').split(os.pathsep) if p]\n"
        "for d in distributions(path=paths+sys.path):\n"
        "    n=(d.metadata or {}).get('Name'); v=getattr(d,'version',None)\n"
        "    if n and v: have.setdefault(canonicalize_name(n), v)\n"
        "miss=[]; observed=[]; checks=[]\n"
        f"for item in {requirements!r}:\n"
        "    r=Requirement(item)\n"
        "    if r.marker is not None and not r.marker.evaluate():\n"
        "        checks.append({'requirement':item, 'status':'not_applicable'}); continue\n"
        "    got=have.get(canonicalize_name(r.name))\n"
        "    status='missing' if got is None else ('satisfied' if r.specifier.contains(got, prereleases=True) else 'version_mismatch')\n"
        "    if status!='satisfied': miss.append(item)\n"
        "    checks.append({'requirement':item, 'status':status, 'version':got})\n"
        "    observed.append({'name': canonicalize_name(r.name), 'version': got})\n"
        "exe=os.stat(sys.executable)\n"
        "print(json.dumps({'missing': miss, 'observed_distributions': observed, 'checks': checks,\n"
        "                  'interpreter_identity': [exe.st_dev,exe.st_ino,exe.st_size,exe.st_mtime_ns],\n"
        "                  'pip_discoverable': find_spec('pip') is not None,\n"
        "                  'interpreter': sys.executable, 'python_version': sys.version.split()[0]}))\n"
    )
    try:
        from core.sandbox import limits_for_profile, readonly_overrides_for

        root = Path(state.root).resolve()
        interpreter, environment = _python_binding(dependency_root, interpreter, pythonpath)
        status, rc, out_b, err_b = await spawn_and_wait(
            interpreter, "-IBc", probe, state=state,
            timeout=min(timeout, 60),
            cwd=str(root), writable_roots=[], readonly_roots=[*readonly_overrides_for(state), root],
            sandbox_ephemeral=True, network_access=False,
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


def _installation_denial(state: State, missing: list[str]) -> dict | None:
    """The installer downloads wheels. The payload's network policy is separate."""
    from core.runtime_capabilities import EXTERNAL_DOWNLOAD_CAPABILITY, has_runtime_capability
    from core.sandbox import shell_is_read_only
    from core.side_effect_contract import promised_read_only

    probe_only = shell_is_read_only(state)
    read_only = probe_only or promised_read_only(state) is not None
    if not read_only and has_runtime_capability(state, EXTERNAL_DOWNLOAD_CAPABILITY):
        return None
    return {
        "status": "error", "reason": "dependency_install_not_authorized",
        "error": ("只读任务不能安装缺失的依赖。" if read_only else
                  "当前任务约束禁止外部检索或下载，不能下载缺失的依赖。"),
        "missing": missing, "installation_attempted": False, "code_executed": False,
        "read_only_shell": read_only,
        **({"write_boundary": "none" if probe_only else "scratch"} if read_only else {}),
    }


def _pip_failure(stderr: str, phase: str) -> tuple[str, str]:
    # Pip can end a series of connection failures with "no matching
    # distribution". A failed index lookup cannot establish availability.
    detail = stderr.lower()
    if phase == "download":
        if any(marker in detail for marker in ("timed out", "connecttimeout", "readtimeout",
                                               "connection timeout", "timeouterror")):
            return "dependency_connection_timeout", "连接或读取软件包索引、下载文件时超时"
        if any(marker in detail for marker in ("could not fetch url", "retrying (retry",
                                               "connectionerror", "failed to establish a new connection",
                                               "nameresolutionerror", "certificate_verify_failed")):
            return "dependency_connection_failed", "访问软件包索引或下载文件失败，包是否可用仍未确认"
    if ("resolutionimpossible" in detail or "requires a different python" in detail
            or "require a different python version" in detail
            or re.search(r"\(from versions:\s*\d", detail)):
        return "dependency_version_mismatch", "可见版本与依赖约束或 Python 版本不兼容"
    if "no matching distribution found" in detail or "(from versions: none)" in detail:
        return "dependency_no_matching_distribution", "当前来源未找到适用的预编译包"
    return "dependency_install_failed", "依赖准备失败，原因尚未确认"


async def _install_requirements(requirements: list[str], state: State, target: Path,
                                *, interpreter=None, constraints=None) -> dict | None:
    """Install run-local dependencies without ever mutating the trusted image."""
    if invalid := _requirements_error(requirements):
        return invalid

    denial = _installation_denial(state, requirements)
    if denial:
        return denial
    from core.execution_context_facts import restricted_read_refusal
    if refusal := restricted_read_refusal():
        return {**refusal, "missing": requirements, "installation_attempted": False,
                "code_executed": False}
    target.mkdir(parents=True, exist_ok=True)
    directory = _directory_identity(target)
    interpreter, _ = _python_binding(target, interpreter)
    from core.execution_target import current
    from core.sandbox import SandboxLimits

    # Isolate both Python startup and pip configuration. Pip still honors an
    # explicit PIP_CONFIG_FILE under --isolated, including in the offline phase.
    target_spec = current()
    execution_target = target_spec.spec
    installer_env = {"PIP_CONFIG_FILE": "/dev/null" if target_spec.kind == "wsl" else os.devnull}
    if sys.platform.startswith("linux") or target_spec.kind == "wsl":
        # Even offline, pip builds a User-Agent via distro. Landlock lets it
        # stat /etc/debian_version but denies open(). Use the already readable
        # vendor os-release directory for pip only, without granting /etc.
        installer_env["UNIXCONFDIR"] = "/usr/lib"
    pip = (interpreter, "-I", "-m", "pip")
    installer = {
        "sandbox_home": "own", "sandbox_private_cache": True,
        "sandbox_restricted_reads": True,
        "sandbox_environment": installer_env,
    }
    install_limits = SandboxLimits(
        memory_bytes=2 * 1024**3,
        cpus=2,
        pids=64,
        walltime_seconds=300,
        storage_bytes=2 * 1024**3,
        output_bytes=4 * 1024**2,
    )
    # Keep the transient wheelhouse inside the run's already-frozen mount.
    from shared.lib.private_files import mkdir_private
    wheelhouse = target.parent.resolve() / f"harness-wheelhouse-{uuid4().hex}"
    mkdir_private(wheelhouse, exist_ok=False)
    status = "spawn_failed"
    phase = "download"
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
        # Only the wheel download requests network access. No source build hooks.
        status, rc, _, stderr_b = await spawn_and_wait(
            *pip, "download", "--isolated", "--quiet", "--no-cache-dir",
            "--index-url", "https://pypi.org/simple", "--only-binary=:all:",
            "--dest", _runtime_path(wheelhouse), *constraint_args, *requirements,
            state=state,
            timeout=300,
            cwd=str(wheelhouse),
            writable_roots=[wheelhouse],
            readonly_roots=[],
            sandbox_limits=install_limits,
            network_access=True, **installer,
        )
        stderr = stderr_b.decode("utf-8", errors="replace")
        if status == "done" and rc == 0:
            phase = "install"
            if (current().spec != execution_target or not _check_dependency_root(target)
                    or _directory_identity(target) != directory):
                return _environment_changed()
            # An interrupted pip upgrade may leave the old versions in METADATA
            # alongside partially replaced modules. Invalidate before writing.
            _environment_receipt(state).unlink(missing_ok=True)
            status, rc, _, stderr_b = await spawn_and_wait(
                *pip, "install", "--isolated", "--quiet", "--upgrade",
                "--no-index", "--find-links", _runtime_path(wheelhouse),
                "--target", _runtime_path(target), *constraint_args, *requirements,
                state=state,
                timeout=300,
                cwd=str(target),
                writable_roots=[target],
                readonly_roots=[wheelhouse],
                sandbox_read_grants=[wheelhouse],
                sandbox_limits=install_limits,
                network_access=False, **installer,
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
        return {"status": "error", "error": "依赖准备阶段超过 5 分钟", "missing": requirements,
                "reason": "dependency_process_timeout", "installer_stage": phase,
                "installer_error": stderr[-1200:]}
    if status == "cancelled":
        return {"status": "cancelled", "error": "依赖环境准备已取消", "missing": requirements}
    if status == "spawn_failed":
        return {"status": "error", "error": f"沙盒装包器启动失败：{stderr[:500]}",
                "missing": requirements}
    if rc == 0:
        return None
    reason, detail = _pip_failure(stderr, phase)
    return {
        "status": "error",
        "reason": reason, "installer_stage": phase,
        "error": f"{', '.join(requirements)}：{detail}。",
        "missing": requirements,
        "installer_error": stderr[-1200:],
    }


def _dependency_root(state: State) -> Path:
    return Path(state.root).resolve() / ".harness" / "python-packages"


def _check_dependency_root(root: Path) -> bool:
    # A path-list separator would also expose an unrelated directory to Python.
    from core.execution_target import current
    separator = ":" if current().kind == "wsl" else os.pathsep
    return (root.resolve(strict=False) == root and (not root.exists() or root.is_dir())
            and separator not in _runtime_path(root))


def _directory_identity(root: Path) -> list[int] | None:
    if not root.is_dir():
        return None
    stat = root.stat()
    return [stat.st_dev, stat.st_ino]


def _environment_changed() -> dict:
    return {"status": "error", "reason": "python_environment_changed",
            "error": "本次运行的 Python 环境已变化或记录无效。请用 execute_python 重新准备所需依赖。"}


def _environment_receipt(state: State) -> Path:
    # Outside the package installer's sole writable directory.
    return Path(state.root) / "python_environment.json"


async def managed_python_environment(state: State, *, timeout: int) -> dict:
    """Recheck a run-owned receipt without granting installation or executing its paths."""
    from core.execution_target import current
    from shared.lib.json_file import read_object

    path = _environment_receipt(state)
    changed = dict(_environment_changed(), installation_attempted=False, code_executed=False)
    try:
        if path.is_symlink():
            return changed
        if not path.exists():
            return {"status": "success"}
        saved = read_object(path)
        root = _dependency_root(state)
        if (saved.get("run_id") != state.run_id or saved.get("execution_target") != current().spec
                or saved.get("dependency_root") != str(root) or not _check_dependency_root(root)
                or not saved.get("requirements") or _requirements_error(saved["requirements"])):
            return changed
        # Never pass executable paths, additional search paths or installer
        # arguments from a receipt back to the OS.
        interpreter, _ = _python_binding(root)
        if interpreter != saved.get("launcher"):
            return changed
        checked = await prepare_python_environment(state, saved["requirements"], timeout=timeout,
                                                   check_only=True)
        if checked["status"] != "success":
            return {**checked, "installation_attempted": False, "code_executed": False}
        verified = checked["environment"]
        if (checked["missing"] or {**verified, "status": "installed"} != saved
                or path.is_symlink() or read_object(path) != saved):
            return {**changed, "checks": checked["checks"]}
        return {"status": "success", "environment": verified}
    except (OSError, ValueError):
        return changed


async def prepare_python_environment(
    state: State, requirements: list[str] | None = None, *, timeout: int = 300,
    interpreter: str | None = None, pythonpath: str | None = None,
    check_only: bool = False,
) -> dict:
    """Runtime-owned environment preparation reused by ordinary Python adapters.

    No model-supplied environment record or cached success grants availability.
    On recovery the same run-local files are probed again before any install.
    The optional interpreter/path arguments belong to trusted adapters, which
    must use this same binding for their subsequent execution.
    """
    from core.execution_target import current
    from core.sandbox import shell_is_read_only
    from core.side_effect_contract import promised_read_only

    requested = [] if requirements is None else requirements
    dependency_root = _dependency_root(state)
    environment = {"status": "unavailable", "dependency_root": str(dependency_root),
                   "run_id": state.run_id, "execution_target": current().spec,
                   "requirements": requested,
                   "verification": "declared_distribution_versions" if requested else "not_requested",
                   "runtime_ref_kind": "binding_and_declared_distributions" if requested else "binding_only"}
    if invalid := _requirements_error(requested):
        return {**invalid, "environment": environment, "installation_attempted": False,
                "code_executed": False}
    if not _check_dependency_root(dependency_root):
        return {"status": "error", "reason": "dependency_root_unavailable",
                "error": "The run-local dependency directory redirects outside its runtime allocation.",
                "environment": environment}
    ordinary = interpreter is None and pythonpath is None
    interpreter, execution_env = _python_binding(dependency_root, interpreter, pythonpath)
    directory = _directory_identity(dependency_root)
    probe = {"status": "success", "missing": [], "observed_distributions": [], "checks": []}
    if requested:
        probe = await _probe_python_environment(requested, state, dependency_root, timeout=timeout,
                                                interpreter=interpreter, pythonpath=pythonpath)
    if probe["status"] != "success":
        return {**probe, "environment": environment}
    if (current().spec != environment["execution_target"] or not _check_dependency_root(dependency_root)
            or _directory_identity(dependency_root) != directory):
        return {**_environment_changed(), "environment": environment}
    missing = probe["missing"]
    denial = _installation_denial(state, missing) if missing or check_only else None
    if missing and not check_only:
        if denial:
            return {**denial,
                    "environment": {**environment, "observed_distributions": probe["observed_distributions"]}}
        try:
            failure = await _install_requirements(missing, state, dependency_root,
                                                   interpreter=interpreter, constraints=requested)
        except Exception as exc:
            failure = {"status": "error", "reason": "dependency_install_failed",
                       "error": "Run-local Python dependency installation failed",
                       "installer_error": f"{type(exc).__name__}: {exc}"[:1200], "missing": missing}
        if failure is not None:
            return {**failure, "environment": {**environment, "observed_distributions": probe["observed_distributions"]}}
        if current().spec != environment["execution_target"] or not _check_dependency_root(dependency_root):
            return {**_environment_changed(), "environment": environment}
        directory = _directory_identity(dependency_root)
        previous = probe
        probe = await _probe_python_environment(requested, state, dependency_root, timeout=timeout,
                                                interpreter=interpreter, pythonpath=pythonpath)
        if probe["status"] != "success":
            return {**probe, "environment": environment}
        if (current().spec != environment["execution_target"] or not _check_dependency_root(dependency_root)
                or _directory_identity(dependency_root) != directory
                or any(previous.get(k) != probe.get(k) for k in ("interpreter", "interpreter_identity"))):
            return {**_environment_changed(), "environment": environment}
        if probe["missing"]:
            checks = probe.get("checks", [])
            mismatch = any(item["status"] == "version_mismatch" for item in checks)
            return {"status": "error", "error": "依赖安装后，实际执行环境仍不满足声明。",
                    "reason": "dependency_version_mismatch" if mismatch else "dependency_missing_after_install",
                    "installer_stage": "verification", "checks": checks,
                    "missing": probe["missing"], "environment": {**environment,
                    "observed_distributions": probe["observed_distributions"]}}
        interpreter, execution_env = _python_binding(dependency_root, interpreter, pythonpath)
    environment.update({"launcher": interpreter, "interpreter": probe.get("interpreter", interpreter),
                        "interpreter_identity": probe.get("interpreter_identity"),
                        "dependency_root_identity": directory,
                        "python_version": probe.get("python_version"),
                        "pythonpath": execution_env.get("PYTHONPATH", ""),
                        "observed_distributions": probe["observed_distributions"]})
    environment["runtime_ref"] = "python:" + hashlib.sha256(json.dumps(
        {k: v for k, v in environment.items() if k != "status"},
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if check_only:
        from core.execution_context_facts import restricted_read_refusal

        pip = probe.get("pip_discoverable")
        block = restricted_read_refusal() if missing and not denial else None
        if denial:
            guidance = denial["error"]
        elif block:
            guidance = "当前执行位置不支持安装所需的受限读取。"
        elif pip is False:
            guidance = "策略允许准备依赖，但此解释器未发现安装器 pip。"
        else:
            guidance = "缺项可在执行代码时按策略尝试准备。"
        return {
            "status": "success",
            "read_only_shell": bool(denial and denial["read_only_shell"]),
            **({"write_boundary": denial["write_boundary"]} if denial and "write_boundary" in denial else {}),
            "install_allowed_by_policy": denial is None, "pip_discoverable": pip,
            **({"installation_block": block} if block else {}),
            "missing": missing, "checks": probe["checks"],
            "environment": {**environment, "status": "missing" if missing else "satisfied"},
            "note": "仅检查当前解释器的发行包版本，未验证导入或安装可行性。" + guidance,
        }
    environment["status"] = "installed"
    if (requested and ordinary and not shell_is_read_only(state)
            and promised_read_only(state) is None):
        from shared.lib.json_file import write_object
        write_object(_environment_receipt(state), environment)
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


# matplotlib 缺字形时打的两种话：
#   "Glyph 20013 (\N{CJK UNIFIED IDEOGRAPH-4E2D}) missing from font(s) DejaVu Sans."
#   "findfont: Font family 'X' not found."
_MISSING_GLYPH_RE = re.compile(
    r"Glyph\s+\d+\b[^\n]*missing from (?:current )?font", re.IGNORECASE)
_FINDFONT_FALLBACK_RE = re.compile(
    r"findfont:[^\n]*(?:not found|Falling back)", re.IGNORECASE)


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
    code: str | None = None,
    timeout: int = 300,
    cwd: str | None = None,
    requirements: list[str] | None = None,
    **internal: Any,
) -> dict:
    resource_profile = internal.pop("resource_profile", None)
    # No mode switch: an unrecognised request to inspect must never run a payload.
    has_check_flag = "inspect_only" in internal or "check_only" in internal
    if code is None and requirements and cwd is None and not has_check_flag:
        from core.execution_target import current
        checked = await prepare_python_environment(state, requirements, timeout=timeout, check_only=True)
        return {**checked, "execution_target": current().spec,
                "code_executed": False, "installation_attempted": False}
    if has_check_flag or not isinstance(code, str) or not code.strip():
        return {"status": "error", "code_executed": False,
                "error": "请提供非空 code 执行，或仅传 requirements 检查依赖并省略 code、cwd 和检查开关。"}

    # The ordinary executor already owns a mandatory OS execution boundary.
    # Code syntax does not request extra authority. Resource/remote actions
    # retain their typed approval path; local code does not create a human gate.
    from core import tool_errors as _errs
    from shared.lib import dangerous_commands as _dc

    from core.execution_context_facts import restricted_read_refusal
    from core.project_workspace import prepare_execution_directory, validate_tool_cwd
    from core.sandbox import research_read_grants

    # Refresh the actual grants below: preparing packages may add a private root.
    if research_read_grants(state) and (refusal := restricted_read_refusal()):
        return {**refusal, "installation_attempted": False, "code_executed": False}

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
    grants = research_read_grants(state)
    status, rc, out_b, err_b = await spawn_and_wait(
        prepared["interpreter"], "-c", code_to_run, state=state, timeout=timeout,
        sandbox_read_grants=list(grants), sandbox_private_cache=bool(grants),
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
    _tofu = _missing_glyph_summary(out + "\n" + err)
    if _tofu:
        result["figure_glyph_warning"] = _tofu
    return result


register_tool(
    ToolDefinition(
        name="execute_python",
        description=(
            "在操作系统沙盒里执行 Python 代码。普通代码未获外网授权，"
            "写入限于获准的工作区和临时路径。实际网络和资源限制见当前后端报告。"
            "SSH 连接请用 `resource(action='connect')`，远程命令用 `remote_exec` / "
            "`remote_job`；本工具的 socket 受限不能证明服务器不可达。"
            "默认 cwd 为节点工作目录，timeout=300s。"
            "同一 RunAttempt 内与 Bash 共用严格 FIFO 队列；每次解释器都是全新进程，"
            "不会继承上一条命令的 cwd、环境变量或后台进程。"
            "可选择初始 resource_profile，接近资源上限时框架自动扩容到冻结天花板；"
            "资源失败后不会盲目重跑可能已有部分写入的代码。"
            "只传 requirements=['numpy', 'pandas']、省略 code 即只读检查当前解释器的包版本和安装权限，"
            "不执行用户代码、不联网、不安装。缺包不代表不能安装。"
            "同时传 code 和 requirements 时，已有依赖直接复用，缺项才按权限尝试准备 run-local 依赖。"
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
                    "description": "包名/版本约束。请逐项列出额外依赖，不支持 extras 语法。省略 code 时仅离线检查，提供 code 时缺项按权限尝试安装。",
                },
            },
            "required": [],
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
        allowed_node_types=["analysis", "postprocess", "observation", "derivation", "writing", "_reviewer",
                            "_orchestrator", "orchestrator"],
        internal_only=False,
        risk_level="high",         # Python 进程访问系统 = 高风险
    ),
    _execute_python,
)
