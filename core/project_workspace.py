"""Project-worktree observation shared by every Harness node.

Nodes never run Git commands and do not decide commit boundaries.  The
Platform lends the runtime one Session worktree.  Every scientific node has a
stable top-level directory in that worktree: downstream nodes read upstream
directories directly, while writes remain confined to the current owner's
directory.  The Platform remains the only component allowed to create commits.

## 写边界的分工（2026-08-13 重构）

- **墙** = 进程沙箱（core/sandbox.py）：模型的 shell / python 子进程在
  spawn 那一刻被钉住可写面，越界写在写的那一行拿到 Permission denied。
- **权威** = 提交闸：dangerous_commands 硬拒改写历史的 git；平台 checkpoint
  用自己 DB 记的 head fail-closed 校验（project_repository）。
- **见证** = 本模块的 capture/enforce：每次工具调用后对照 `git status`，
  发现越界写只**报告**（transcript 事件 + 工具结果附注），不回退、不隔离、
  不删除 —— 本模块没有任何销毁能力。

此前这里是一套"拍快照 → 比对 → 推断作者 → 撤销"的事后取证机器（chmod 墙 /
字节基线 / 调用级+run 级双作用域 / 隔离区 / 归因分类），推断错过两回，
代价都是真数据（2026-08-11 六份 LAMMPS 日志 + 一份评审意见；2026-08-13
orchestrator 自己的三份产物）。根因是它判"文件系统上出现了什么"而不是
"谁写的" —— 后者在 spawn 那一刻是构造事实，事后只能猜。整套已删除。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from core.naming import canonical_node_type, same_node
from core.tool_errors import ToolRejection as _ToolRejection

_SAFE_SEGMENT = re.compile(r"[^A-Za-z0-9._-]+")
#: 工作区当前内容的指纹 = 影子 tree 的 OID。progress_breaker.durable_signature
#: 拿它判"这一轮世界变没变"，所以它必须是内容寻址的、且每次观测都刷新。
FINGERPRINT_KEY = "_project_workspace_fingerprint"
#: 上一次观测时的影子 tree —— "这一次工具调用改了什么"的比较基准。
_BASELINE_TREE_KEY = "_project_workspace_baseline_tree"
#: 超过这个大小的文件不进影子 tree（进去就等于每次工具调用往对象库塞一份
#: 副本；一份每步都在长的模拟日志能把仓库撑爆）。它们只记身份不记内容。
_MAX_OBSERVED_BLOB_BYTES = 5_000_000
#: 一次观测送进 transcript 的 diff 上限。单文件先截，总量再截，都留标记。
_MAX_FILE_PATCH_BYTES = 16_000
_MAX_PATCH_BYTES = 64_000
#: 节点 → 它在 Project 工作区里拥有的写作用域。**唯一真相源**：CLI 建仓
#: （core/project_bootstrap）、平台建仓与 checkpoint 闸（platform/backend
#: project_repository 的镜像 + 契约测试）、产物落点（core/paths）、跨节点读
#: （state._artifact_search_dirs）全部从这里推，不各写一份。
#:
#: 调度器的作用域是 `notes/` —— 用户看得见的研究记录目录，装它写给用户的
#: 笔记、结论、快速出的图、编译出的 PDF。它**没有私人抽屉**：草稿和试算落
#: run 自己的目录（见 `working_directory`），给用户看过的东西必须已经在记录里。
#: 2026-09-10 之前它的作用域是 `.research/orchestration/`：真项目里躺着
#: `run_scan_E2.py`、`ising_results.json`、`test_ws.txt`，还有一次它把论文 PDF
#: 编译在那里，用户在文件树里找不到（那个目录整片被折成"平台记账"）。
_NODE_WORKSPACES = {
    "literature": "literature",
    # 目录按「它是研究里的什么」命名，不按节点名（2026-09-12 改名：
    # hypothesis→plan、experiment→experiments、postprocess→figures、writing→paper）。
    # 键仍是节点类型 —— 节点是谁不变，变的只是它的东西在文件夹里叫什么。
    "analysis": "plan",
    "data": "data",
    "experiment": "experiments",
    "observation": "observation",
    "derivation": "derivation",
    "postprocess": "figures",
    "writing": "paper",
    "_reviewer": "reviews",
    "reviewer": "reviews",
    "_orchestrator": "notes",
    "orchestrator": "notes",
    "_curator": "MEMORY.md",
    "memory_curator": "MEMORY.md",
}

#: 相对路径锚在 run 目录 `scratch/` 而不是自己作用域的节点。
#:
#: 调度器一边跟用户对话一边试算：写个脚本、算个表、画张草图。这些是草稿，
#: 不是研究记录 —— 落进 `notes/` 就是把 `test_ws.txt` 摆到用户面前。所以它
#: 键入的相对路径落 `<run>/scratch/`（随 run 生灭，gitignore）；要进记录的
#: 东西它得**指名**：`project/notes/<文件>`、`save_artifact`、或 compile_latex
#: 的产物（产物目录锚在 `notes/`，见 core/paths._node_anchor）。
#: 呈现闸（core/loop_hooks_builtin `presentation_gate`）保证摆进对话的路径
#: 都在记录里。
_SCRATCH_ANCHORED = frozenset({"_orchestrator", "orchestrator"})


def producing_node_dirs() -> tuple[str, ...]:
    """producing 节点的目录（去重、保持表序）—— 建仓与"上游目录可读"提示都用它。"""
    out: list[str] = []
    for node_type, owned in _NODE_WORKSPACES.items():
        if node_type.startswith("_") or node_type in _SYSTEM_NODE_ALIASES:
            continue
        if owned not in out:
            out.append(owned)
    return tuple(out)


def system_node_dirs() -> tuple[str, ...]:
    """架构节点（reviewer / orchestrator）的目录；文件作用域的（curator）不算。"""
    out: list[str] = []
    for node_type in _SYSTEM_NODE_ALIASES:
        owned = _NODE_WORKSPACES[node_type]
        if not Path(owned).suffix and owned not in out:
            out.append(owned)
    return tuple(out)


#: 架构节点在表里不带下划线的别名 —— 它们不是 producing 节点。
_SYSTEM_NODE_ALIASES = ("reviewer", "orchestrator", "memory_curator")


def owning_node_for_path(worktree, path) -> str | None:
    """这条路径归哪个节点所有 —— 反查 `_NODE_WORKSPACES`。

    有了它，"你越界了"就能变成"这是 X 的东西，去让 X 做"。只说不许而不说该
    找谁，调用方唯一能做的就是重试（E2E v25 实测：orchestrator 撞了 3 次）。
    """
    from pathlib import Path as _Path

    try:
        relative = _Path(path).resolve().relative_to(_Path(worktree).resolve())
    except (ValueError, OSError):
        return None
    parts = relative.parts
    if not parts:
        return None
    for node_type, owned in _NODE_WORKSPACES.items():
        if node_type.startswith("_"):
            continue  # 同一目录有带下划线与不带的两个别名，返回可读的那个
        owned_parts = _Path(owned).parts
        if parts[: len(owned_parts)] == owned_parts:
            return node_type
    return None


def validate_deliverable_projection(project_root, node_type: str, rel_path: str) -> str:
    """At dispatch and publication, allow an ordinary file in this node or unowned space."""
    root = Path(project_root).resolve()
    rel = Path(str(rel_path or "").strip())
    if not rel.parts or rel.is_absolute() or ".." in rel.parts:
        raise ProjectWorkspaceError(f"交付路径必须相对项目根目录：{rel_path!r}")
    if not ordinary_workspace_file(root, root / rel, owner=node_type):
        raise ProjectWorkspaceError(
            f"{node_type} 只能交付到本节点目录或项目公共区域的普通文件：{rel_path!r}"
        )
    return rel.as_posix()


def project_deliverable(state, path: str, content: str, *, artifact_id: str | None = None) -> str:
    """Publish already saved text without granting the model general write access."""
    from core.workspace_files import publish_text
    from core.side_effect_contract import requires_new_evidence
    from core.sandbox import delivery_path_authorized
    from core.side_effect_contract import promised_read_only, refuse_user_source_write

    root = Path(state.project_worktree).resolve()
    relative = validate_deliverable_projection(root, state.node_type, path)
    refuse_user_source_write(promised_read_only(state), relative)
    target = root / relative
    if not delivery_path_authorized(state, root, target):
        raise ProjectWorkspaceError(f"交付路径没有写权限：{relative!r}")
    # A named handoff gives the artifact a publication slot, never ownership
    # of whatever a producer (or the user) happened to place at that path.
    # Only a completed publication can authorize the next revision. In
    # particular, saving a ledger version after a conflict cannot claim it.
    prior = state.hook_state.get("_published_deliverable") or {}
    owned = (artifact_id and prior.get("artifact_id") == artifact_id
             and prior.get("path") == relative)
    digest = publish_text(checked_output_path(target), content,
                          exclusive=requires_new_evidence(state, target),
                          previous_digest=prior.get("sha256") if owned else None)
    if artifact_id:
        state.hook_state["_published_deliverable"] = {
            "artifact_id": artifact_id, "path": relative, "sha256": digest,
        }
    return relative


class ProjectWorkspaceError(RuntimeError, _ToolRejection):
    """A Platform-provided workspace is not a safe Git worktree.

    这是**故意的拒绝**（路径越界、工作树不安全），不是代码崩了 —— 继承
    ToolRejection，dispatch 才会把它记成 rejected 而不是 tool_exception。
    实测本机 1038 条工具失败里，15 条 `ProjectWorkspaceError: Path escaped
    the Project boundary` 一直被当成异常展示，读起来像平台出故障。
    """


def _segment(value: str) -> str:
    clean = _SAFE_SEGMENT.sub("-", str(value)).strip("-.")
    return (clean or "run")[:128]


def _git(
    root: Path,
    *args: str,
    check: bool = True,
    stdin: str | None = None,
    env: dict[str, str] | None = None,
) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
        env={**os.environ, **env} if env else None,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[-1000:]
        raise ProjectWorkspaceError(f"git {' '.join(args)} failed: {detail}")
    return result.stdout


def _git_status(root: Path, *args: str) -> tuple[int, str]:
    """需要看**退出码**的 git 调用（`merge-base --is-ancestor` 靠退出码表态）。

    `_git(check=False)` 只给 stdout —— 用它判断"是不是祖先"会永远得到空串，
    判据静默失效。这类"用错通道所以门是哑的"是今晚的高频缺陷，单独开一个入口。
    """
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=30, check=False,
    )
    return result.returncode, result.stdout


def bind_project_workspace(state: Any, project_worktree: Path | str | None) -> None:
    """Bind one run to its stable, policy-owned Project directory."""
    if project_worktree is None:
        return
    root = Path(project_worktree).expanduser().resolve(strict=False)
    if not root.is_dir():
        raise ProjectWorkspaceError(f"Project worktree does not exist: {root}")
    top = Path(_git(root, "rev-parse", "--show-toplevel").strip()).resolve()
    if top != root:
        raise ProjectWorkspaceError("Project workspace must be the Git worktree root")
    node_type = canonical_node_type(str(state.node_type))
    if node_type == "editor":
        # Preserve the research identity on creation and resume. No directory
        # in the project belongs to the editor, even under runs/extensions/.
        # The usual unbound work and record directories live inside state.root.
        state.project_worktree = root
        state.workspace_root = None
        state.workspace_relative_path = None
        state.workspace_records_dir = None
        return
    owned = _NODE_WORKSPACES.get(node_type)
    if owned is None:
        # Unknown extension nodes get an isolated run directory.  They cannot
        # silently claim one of the six scientific owners' stable roots.
        owned = f"runs/extensions/{_segment(state.node_type)}/{_segment(state.run_id)}"
    relative = Path(owned)
    working = root / relative
    # 作用域可以是**一个文件**（curator 只拥有 MEMORY.md），也可以是一个目录。
    # 这个区分只在这里做一次 —— 谁分配作用域，谁负责说清楚它是什么形状；
    # 别处再靠路径字符串猜一遍，就会出 `MEMORY.md/artifacts` 那种目录/文件
    # 类型混淆（E2E v7 curator 三次 NotADirectoryError 就是这么来的）。
    # 判据用"最后一段带扩展名"而不是硬编码 MEMORY.md：以后再有文件作用域的
    # 节点，名单式判断会默认漏过。
    file_scoped = bool(relative.suffix)
    # Binding allocates an identity; an existing symlink cannot move that
    # allocation to a different file, node directory or external/control tree.
    if working.resolve(strict=False) != root / relative:
        raise ProjectWorkspaceError("Project workspace allocation was redirected by a symlink")
    if file_scoped:
        working.parent.mkdir(parents=True, exist_ok=True)
        if not working.exists():
            working.touch(exist_ok=False)
        working = working.parent
    else:
        working.mkdir(parents=True, exist_ok=True)
    state.project_worktree = root
    state.workspace_root = working
    if canonical_node_type(str(state.node_type)) == "writing" and not file_scoped:
        # Mount the publisher's directory read-only even for a process launched
        # before the first export. No empty delivery receipt is fabricated.
        archive, _ = manuscript_publication_paths(state)
        if not archive.exists() and not archive.is_symlink():
            try:
                archive.mkdir(exist_ok=True)
            except PermissionError:
                pass  # A read-only checkout still supports reading an existing paper.
    state.workspace_relative_path = owned
    # 记录落在节点**自己的目录**里（正文就是文件，没有 artifacts/ 这一层）；
    # 文件作用域的节点没有可写目录 —— 它的交付物就是那个文件本身，记录留在
    # run 本地（None 表示"没有 Git 内的记录目录"）。
    state.workspace_records_dir = None if file_scoped else working
    state.hook_state["_project_workspace_expected_head"] = _git(root, "rev-parse", "HEAD").strip()


def _scratch_scope(state: Any) -> str:
    if getattr(state, "node_type", "") == "_orchestrator":
        scope = (getattr(state, "hook_state", None) or {}).get("_conversation_workspace")
        if scope:
            return hashlib.sha256(scope.encode()).hexdigest()[:24]
    return ""


def run_scratch_directory(state: Any) -> Path:
    r"""Stable private scratch, compact enough for Windows process cwd.

    CreateProcess does not accept a long current directory, even with a \\?\
    prefix. Keep the run ID/state directory unchanged and place only its private
    scratch under the Project's already ignored runtime tree when needed.
    """
    path = Path(state.root) / "scratch"
    scope = _scratch_scope(state)
    if scope:
        path /= scope
        if path.resolve(strict=False) != Path(state.root).resolve() / "scratch" / scope:
            raise ProjectWorkspaceError("Research scratch directory was redirected")
    project = getattr(state, "project_worktree", None)
    if sys.platform == "win32" and len(str(path)) >= 248 and project is not None:
        identity = str(Path(state.root).resolve()) + ("/" + scope if scope else "")
        key = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
        path = Path(project) / ".research" / "runtime" / "cwd" / key
    return path


def private_run_roots(state: Any) -> tuple[Path, ...]:
    root = Path(state.root).resolve(strict=False)
    if str(getattr(state, "node_type", "")) in _SCRATCH_ANCHORED:
        scratch = run_scratch_directory(state).resolve(strict=False)
        if _scratch_scope(state):
            return (scratch,)
        if not scratch.is_relative_to(root):
            return root, scratch
    return (root,)


def working_directory(state: Any, *, create: bool = True) -> Path:
    """Return the default cwd for model-controlled file and process tools.

    这个目录同时是**模型键入的相对路径**的锚点，和 `core.paths.node_output_dir`
    给出的**本节点产物目录**的父目录 —— 两者必须是同一个地方，否则"谁建的"和
    "谁来找"就会分叉：prepare 把 manuscript 建在一处、stage/compile 在另一处找，
    两边都不报错，图就是进不了稿子（E2E v20 实测）。
    """
    bound = getattr(state, "workspace_root", None)
    if bound is not None:
        path = Path(bound)
        if str(getattr(state, "node_type", "") or "") in _SCRATCH_ANCHORED:
            # 调度器没有私人抽屉：相对路径落 run 目录的 scratch/，不落记录。
            # 产物锚点（core/paths._node_anchor）仍在它的作用域 notes/ ——
            # 这是刻意的分叉：草稿归 run，产物归记录。
            path = run_scratch_directory(state)
    else:
        from core.paths import node_outputs_root

        path = node_outputs_root(state)
    control = Path(state.root).resolve(strict=False)
    resolved = path.resolve(strict=False)
    if resolved == control or control.is_relative_to(resolved):
        # A cwd may not turn the whole control tree into a model work area.
        path = control / "work"
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def tool_relpath(state: Any, path: Path | str) -> str:
    """`resolve_tool_path` 的**逆**：要交给模型的那个路径字符串该长什么样。

    路径有两种方言，各有各的锚点，**不能混用**：

      - 交给模型的（工具返回值、提示语里写的下一步）→ 锚在 `working_directory`，
        由本函数产出、`resolve_tool_path` 解析。
      - 写进记录的（artifact metadata、跨节点引用）→ 锚在 Project worktree，
        由 `core.paths.display_relpath` 产出、`resolve_display_relpath` 解析。

    以前只有两个**解析器**，没有对应的**产出函数**，于是想告诉模型"文件在这儿"
    的地方只能自己拼一个 —— hypothesis 的 `stage_analysis_draft` 就拼出了
    `outputs/hypothesis/drafts/x.md`，而它自己那句"下一步请
    save_artifact(content_from_file=…)"用同一套工具**永远读不到那个路径**
    （2026-08-27 实测：绑 worktree 的 run 上 100% 失败）。工具文案许诺的能力，
    接口必须给得出。
    """
    p = Path(str(path)).resolve()
    work_dir = working_directory(state, create=False).resolve()
    try:
        relative = p.relative_to(work_dir)
    except ValueError:
        # 工作目录之外但仍在边界内的，用绝对路径 —— `resolve_tool_path` 收。
        return str(p)
    project = getattr(state, "project_worktree", None)
    if project is not None:
        prefix = _own_directory_prefix(state, Path(project).resolve(), work_dir)
        if prefix and relative.parts[:len(prefix)] == prefix:
            # paper/paper/x 是有意的嵌套时，不能返回 paper/x：那是同节点的
            # Project 坐标。显式 workspace/ 保证工具收据可以无歧义地读写回来。
            return (Path("workspace") / relative).as_posix()
    return relative.as_posix()


def _own_directory_prefix(
    state: Any, project_root: Path, work_dir: Path
) -> tuple[str, ...]:
    """仅真正锚在本节点目录的工具，才接受该目录的 Project 相对坐标。"""
    raw = str(getattr(state, "workspace_relative_path", "") or "")
    owned = Path(raw)
    if (not owned.parts or owned.is_absolute() or ".." in owned.parts
            or str(getattr(state, "node_type", "")) in _SCRATCH_ANCHORED):
        return ()
    target = (project_root / owned).resolve(strict=False)
    if not target.is_dir() or work_dir.resolve(strict=False) != target:
        return ()
    return owned.parts


def _own_node_package(state: Any) -> Path | None:
    """本节点自己的 nodes/<type>/ 目录 —— 只读例外的唯一范围。"""
    node_type = str(getattr(state, "node_type", "") or "").strip()
    if not node_type:
        return None
    try:
        from core.loader import node_dir

        own = node_dir(node_type).resolve()
    except Exception:
        return None
    return own if own.is_dir() else None


class _Candidates(NamedTuple):
    """一个相对路径可能指向哪里。

    `tried` 按**优先级**排（第一个存在的胜出）；`default` 是都不存在时的落点 ——
    显式 `project/` 和 `workspace/` 都只有一个候选，读写指向同一处。
    """

    tried: list[Path]
    default: Path


def _only(path: Path) -> _Candidates:
    """显式前缀给的是显式答案：只有一个候选，它同时也是 default。"""
    return _Candidates([path], path)


def _first_existing(candidates: _Candidates) -> Path:
    for candidate in candidates.tried:
        if candidate.exists():
            return candidate
    return candidates.default


def _relative_candidates(
    state: Any, project_root: Path, path: Path, *, write: bool
) -> _Candidates:
    """Resolve the two coordinates used by tools and Project receipts.

    Ordinary relative paths start at the node's CWD. ``workspace/`` names that
    CWD explicitly. ``project/`` and the actual owning directory prefix (for
    example ``paper/``) name one Project path for both reads and writes.
    Scratch-anchored or custom CWDs retain their own coordinates. Historical
    inputs remain readable; every write still passes the same positive scope.

    """
    parts = path.parts
    work_dir = working_directory(state, create=False)

    if parts and parts[0] == "workspace":
        # 显式前缀 = 显式答案：调用方说了"我的工作区"，不再另找。
        inner = Path(*parts[1:]) if len(parts) > 1 else Path(".")
        return _only((work_dir / inner).resolve(strict=False))
    if not write and str(path) in {"transcript.jsonl", "summary.json", "pause_pending.json"}:
        return _only((Path(state.root) / path).resolve(strict=False))

    own_prefix = _own_directory_prefix(state, project_root, work_dir)
    if own_prefix and parts[:len(own_prefix)] == own_prefix:
        return _only((project_root / path).resolve(strict=False))

    out: list[Path] = []
    if not write and parts and parts[0] == "artifacts":
        # run 本地的产物优先于工作目录下的同名目录（既有优先级，逐字保留）。
        # `.history/` 早已不存在，不再为它留位。
        out.append((Path(state.root) / path).resolve(strict=False))
    out.append((work_dir / path).resolve(strict=False))

    if parts and parts[0] == "project":
        rooted = (
            (project_root / Path(*parts[1:])).resolve(strict=False)
            if len(parts) > 1 else project_root
        )
        return _only(rooted)
    if write:
        # If reading this exact name would find a project file, do not silently
        # create a node-local shadow. An existing directory alone is harmless.
        if ".." not in parts and not out[0].exists():
            other = (project_root / path).resolve(strict=False)
            if other != out[0] and other.is_relative_to(project_root) and other.is_file():
                raise ProjectWorkspaceError(
                    f"相对路径 {str(path)!r} 读取的是已有项目文件，写入却会在节点目录另建同名文件。"
                    f"请明确使用 project/{path.as_posix()} 指定原件，"
                    f"或 workspace/{path.as_posix()} 指定节点副本。写入仍须在授权范围内。"
                )
        return _Candidates(out, out[0])

    # ── 以下只在读侧 ──────────────────────────────────────────────────
    if not _scratch_scope(state) and str(getattr(state, "node_type", "")) in _SCRATCH_ANCHORED:
        # Existing absolute receipts keep their old paths. A relative read can
        # still find a pre-upgrade draft without moving any historical bytes.
        out.append((Path(state.root) / "scratch" / path).resolve(strict=False))
    own = _own_node_package(state)
    if (own is not None and len(parts) > 1 and parts[0] == "nodes"
            and same_node(parts[1], str(getattr(state, "node_type", "") or ""))):
        # harness.yaml 用的就是这种仓库相对写法（`nodes/_reviewer/specs/...`）。
        # 它锚在节点工作目录上会永远"找不到文件"，改用绝对路径又撞边界 —— 两条
        # 路都走不通，那份 spec 就 100% 读不到（而测试全绿：测试不绑 Project）。
        out.append(own.joinpath(*parts[2:]).resolve(strict=False))
    # 工作区根坐标：模型看到的跨节点路径全长这样。越界与否照旧由下面那道
    # 边界检查判 —— 这里只是多给一个候选，不放宽任何一条边界。
    out.append((project_root / path).resolve(strict=False))
    # 都不存在时指回自己的目录：那是模型该先去看的地方，报错也该说那一个。
    return _Candidates(out, out[0])


def ordinary_project_root_file(root: Path, target: Path) -> bool:
    """Shared file boundary for an orchestrator delivery and its Git checkpoint."""
    return target.parent == root and ordinary_workspace_file(root, target)


def ordinary_workspace_file(root: Path, target: Path, *, source: bool = False,
                            owner: str | None = None) -> bool:
    """A single project file with an ordinary, portable name and no redirected parents."""
    import ntpath
    import stat
    from pathlib import PureWindowsPath
    from core.secrets import is_sensitive_path
    from shared.lib.dangerous_commands import match_protected_file_path

    try:
        rel = target.relative_to(root)
    except ValueError:
        return False
    if not rel.parts or is_sensitive_path(target):
        return False
    reserved = {"access", "runs", "uploads", "sessions", "releases"}
    if not source:
        own = _NODE_WORKSPACES.get(canonical_node_type(owner)) if owner else None
        reserved.add("sources")
        reserved.update(name.casefold() for name in _NODE_WORKSPACES.values()
                        if name != own or len(rel.parts) == 1)
    if rel.parts[0].casefold() in reserved or match_protected_file_path(rel.as_posix() + "/", ignore_case=True):
        return False
    current = root
    for part in rel.parts:
        if (part.startswith(".") or part.rstrip(" .") != part or any(c in part for c in '\\:*?"<>|')
                or any(ord(c) < 32 for c in part)
                or (ntpath.isreserved(part) if hasattr(ntpath, "isreserved") else PureWindowsPath(part).is_reserved())):
            return False
        current = current / part
        try:
            entry = current.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(entry.st_mode) or getattr(entry, "st_file_attributes", 0) & 0x400:
            return False
        if current != target:
            if not stat.S_ISDIR(entry.st_mode):
                return False
        elif not stat.S_ISREG(entry.st_mode) or (not source and entry.st_nlink != 1):
            return False
    if not source:
        from core.ledger import workspace_store
        for head in workspace_store(root).heads().values():
            if head.path.casefold() == rel.as_posix().casefold():
                return False
            if head.artifact_type == "manuscript" and target in _manuscript_sources(root, head):
                return False
    return True


#: Framework records written next to the manuscript. They are descriptors, not
#: manuscript bytes: freezing them also freezes the one tool
#: (``configure_manuscript_project``) that can re-point the working root.
MANUSCRIPT_DESCRIPTORS = frozenset({"manuscript_project.json", "manuscript_format.json",
                                    "compilation_inputs.json"})


def manuscript_working_root(worktree) -> Path | None:
    """The manuscript project's declared editable working root, when it has one."""
    import json as _json

    root = Path(worktree).resolve()
    paper = root / _NODE_WORKSPACES["writing"]
    descriptor = paper / "manuscript_project.json"
    try:
        if descriptor.resolve() != descriptor:
            return None
        data = _json.loads(descriptor.read_text(encoding="utf-8"))
        value = data.get("working_root") if isinstance(data, dict) else None
        if not isinstance(value, str) or not value.strip():
            return None
        # Only a specific native project below paper can be editable. Never
        # let a malformed or redirected descriptor unfreeze the entire tree.
        relative = Path(value)
        if relative.anchor or ".." in relative.parts:
            return None
        target = root / relative
        parts = target.relative_to(paper).parts
        if not parts or parts[0] in {"deliveries", "latex_build", "review_snapshots", "rendered"}:
            return None
        if target.resolve() != target or not target.is_dir():
            return None
        return target
    except (OSError, RuntimeError, ValueError):
        return None


def _manuscript_sources(root, head):
    metadata = head.metadata or {}
    snapshot = metadata.get("delivery_snapshot") or {}
    names = [row["path"] for row in snapshot.get("source_files", ())
             if isinstance(row, dict) and isinstance(row.get("path"), str)]
    if not names and isinstance(metadata.get("source_path"), str):
        names.append(metadata["source_path"])
    paper = root / _NODE_WORKSPACES["writing"]
    sources = []
    for name in names:
        path = (root / name).resolve()
        if path.parent == paper and path.name in MANUSCRIPT_DESCRIPTORS:
            continue
        if path.is_relative_to(root):
            sources.append(path)
    return sources


def manuscript_publication_paths(state: Any) -> tuple[Path, ...]:
    """Reader-facing exports and the framework receipt, separate from authoring files."""
    if getattr(state, "node_type", None) == "writing":
        paper = working_directory(state, create=False).resolve()
    elif getattr(state, "project_worktree", None) is not None:
        paper = Path(state.project_worktree).resolve() / _NODE_WORKSPACES["writing"]
    else:
        return ()
    return paper / "deliveries", paper / "delivery_report.json"


def resolve_tool_path(state: Any, value: str, *, write: bool = False, publish_manuscript: bool = False, root_file: bool = False) -> Path:
    """Resolve a tool path and enforce the Project read/write boundary.

    Historical callers commonly prefix paths with ``workspace/``.  Strip that
    logical prefix for Platform-bound runs while preserving explicit run-state
    paths such as ``artifacts/...`` for read-only inspection.
    """
    if sys.platform == "win32" and str(value).startswith("/"):
        from core.execution_target import current
        from core.isolation import target_paths

        if current().kind == "wsl":
            mapped = target_paths().to_windows(str(value))
            if mapped is None:
                raise ProjectWorkspaceError(
                    f"WSL path has no host tool mapping: {value!r}; use a mapped Project path"
                )
            value = mapped
    path = Path(value).expanduser()
    if write:
        from core.sandbox import model_path_is_writable
        project = getattr(state, "project_worktree", None)
        if path.is_absolute():
            resolved = path.resolve(strict=False)
        else:
            if project is not None:
                resolved = _relative_candidates(
                    state, Path(project).resolve(), path, write=True).default
            else:
                if path.parts and path.parts[0] == "workspace":
                    path = Path(*path.parts[1:]) if len(path.parts) > 1 else Path(".")
                resolved = (working_directory(state, create=False) / path).resolve(strict=False)
        if project is not None:
            from core.side_effect_contract import promised_read_only, refuse_user_source_write
            project_root = Path(project).resolve()
            if resolved.is_relative_to(project_root):
                refuse_user_source_write(promised_read_only(state), resolved.relative_to(project_root).as_posix())
        writable = model_path_is_writable(state, resolved, create_only=True)
        if project is not None:
            if (root_file and same_node(state.node_type, "_orchestrator")
                    and (path.parts == ("project", path.name)
                         or (path.is_absolute() and path.parent.resolve() == project_root))):
                from core.sandbox import delivery_path_authorized
                writable = (state.hook_state.get("_deliverable_writes", False)
                            and resolved == project_root / path.name
                            and ordinary_project_root_file(project_root, resolved)
                            and delivery_path_authorized(state, project_root, resolved))
        if publish_manuscript:
            if not path.is_absolute() or resolved != path:
                raise ProjectWorkspaceError("A manuscript export destination was redirected")
            from core.sandbox import manuscript_publisher_can_write
            writable = manuscript_publisher_can_write(state, resolved)
        if not writable:
            if not publish_manuscript and any(resolved.is_relative_to(p) for p in manuscript_publication_paths(state)):
                raise ProjectWorkspaceError("This is a published manuscript file or its receipt. "
                                            "Edit the working source or author notes and submit the new version.")
            scope = getattr(state, "workspace_root", None) or working_directory(state, create=False)
            message = f"Path is outside the model's writable workspace/scratch: {value!r}. Node workspace: {scope}."
            if project is not None and resolved.is_relative_to(Path(project).resolve()):
                from shared.lib.dangerous_commands import match_protected_file_path
                relative = resolved.relative_to(Path(project).resolve()).as_posix()
                if match_protected_file_path(relative):
                    message += " Framework records are managed by their owning tools, such as save_artifact."
            raise ProjectWorkspaceError(message)
        return resolved
    if getattr(state, "project_worktree", None) is None:
        resolved = (
            path.resolve(strict=False)
            if path.is_absolute()
            else (working_directory(state, create=False) / path).resolve(strict=False)
        )
        if not write:
            from core.paths import prefer_existing

            resolved = prefer_existing(state.root, resolved).resolve(strict=False)
        return resolved
    project_root = Path(state.project_worktree).resolve()
    if path.is_absolute():
        resolved = path.resolve(strict=False)
    else:
        resolved = _first_existing(
            _relative_candidates(state, project_root, path, write=write))
    for private_root in private_run_roots(state):
        if resolved == private_root or resolved.is_relative_to(private_root):
            return resolved
    if not (resolved == project_root or resolved.is_relative_to(project_root)):
        # 节点自己的 package（nodes/<own type>/）是**只读**例外。harness.yaml 里
        # 白纸黑字写着 `read_file('nodes/_reviewer/specs/project_synthesis.md')`
        # 之类的指路，而那个位置在 Project 边界外 —— 文案许诺的能力，接口得给得
        # 出，否则模型只能改用绝对路径去撞边界（实测 8 次）。范围严格限自己那个
        # 目录：跨节点 spec 照旧拦，写照旧拦（写权限在下面单独判）。
        if not write:
            own = _own_node_package(state)
            if own is not None and (resolved == own or resolved.is_relative_to(own)):
                return resolved
            # archive_papers returns paths in this user's shared paper library.
            # It is research input, not framework state. Resolve symlinks before
            # checking it, and never extend this grant to writes or credentials.
            from core.paths import literature_papers_dir

            papers = literature_papers_dir().resolve(strict=False)
            if resolved == papers or resolved.is_relative_to(papers):
                return resolved
        raise ProjectWorkspaceError(
            f"Path escaped the Project boundary: {value!r}\n"
            f"可读范围：本 Project 目录 {str(project_root)!r}"
            + (f"、本节点自己的 spec 目录 {str(_own_node_package(state))!r}"
               if _own_node_package(state) is not None else "")
            + "。\n平台代码、别的节点的 spec、框架状态目录都不在可读范围内；"
            "论文库中的 PDF、抽取文本和索引可用 read_file / search_files / list_files 只读访问。"
        )
    return resolved


def private_node_work_directory(state: Any) -> Path:
    """Location of temporary node work, including untrusted extracted inputs."""
    return run_scratch_directory(state) / "node-work"


def checked_output_path(path: Path) -> Path:
    """Reject aliases in an already authorized, canonical host output tree."""
    if path.resolve() != path:
        raise ProjectWorkspaceError(f"Output path was redirected: {path}")
    if path.exists() and not path.is_dir():
        if not path.is_file() or path.stat().st_nlink != 1:
            raise ProjectWorkspaceError(f"Output path is not a standalone file: {path}")
        if not os.access(path, os.W_OK) or not path.stat().st_mode & 0o222:
            raise ProjectWorkspaceError(f"Output path is read-only: {path}")
    return path


def mutable_node_path(state: Any, target: Path) -> Path:
    """Place replaceable node work in private scratch during a read-only request.

    The caller supplies a normal, node-owned path. Never redirect an explicit
    delivery, a different node's file or a user-provided source into scratch.
    """
    from core.sandbox import SandboxContractError, model_path_is_writable
    from core.side_effect_contract import promised_read_only

    root = working_directory(state, create=False).absolute()
    path = Path(target).absolute()
    try:
        relative = path.relative_to(root if path.is_relative_to(root) else root.resolve())
    except ValueError as exc:
        raise ProjectWorkspaceError(f"Work path is outside this node's workspace: {target}") from exc
    if promised_read_only(state):
        root = private_node_work_directory(state)
        if root.is_symlink():
            raise ProjectWorkspaceError("The private node work directory was redirected")
    path = root.resolve() / relative
    try:
        writable = model_path_is_writable(state, path)
    except SandboxContractError as exc:
        raise ProjectWorkspaceError(str(exc)) from exc
    if ".." in relative.parts or not writable:
        raise ProjectWorkspaceError(f"Work path is redirected or outside the allowed scope: {target}")
    return checked_output_path(path)


def prepare_execution_directory(state: Any, value: Path | str) -> Path:
    """Materialize an already-authorized directory at a real execution boundary.

    This explicit preparation is separate from navigation. It grants nothing:
    Core's current model write domain, user read-only promises and
    explicit protected path roles all apply before any parent is created.
    """
    from nodes.experiment.tools.path_roles import matching_path_roles, IMMUTABLE_ROLES

    path = resolve_tool_path(state, str(value), write=True)
    if any(not role.writable or role.container_only or role.role in IMMUTABLE_ROLES
           for role in matching_path_roles(path, state)):
        raise ProjectWorkspaceError("Execution directory is inside an explicitly protected path role")
    if path.exists() and not path.is_dir():
        raise ProjectWorkspaceError(f"Execution directory is not a directory: {value!r}")
    path.mkdir(parents=True, exist_ok=True)
    return path


def validate_tool_cwd(state: Any, value: str | None) -> Path:
    """Select a working directory without assigning it filesystem permissions."""
    if not value:
        return working_directory(state)
    project = getattr(state, "project_worktree", None)
    if project is not None:
        try:
            directory = resolve_tool_path(state, value)
        except ProjectWorkspaceError:
            # A private run workspace can have a separate write grant.
            pass
        else:
            root = Path(project).resolve()
            if directory.is_relative_to(root):
                relative = directory.relative_to(root)
                if relative.parts[:1] not in ((".git",), (".research",)) and directory.exists():
                    if not directory.is_dir():
                        raise ProjectWorkspaceError(f"Tool cwd is not a directory: {value!r}")
                    return directory
    # Missing directories, control paths, and standalone runs keep their
    # original owned-workspace rules. Creating a directory is a write.
    resolved = resolve_tool_path(state, value, write=True)
    if resolved.exists() and not resolved.is_dir():
        raise ProjectWorkspaceError(f"Tool cwd is not a directory: {value!r}")
    return resolved


@dataclass(eq=False, slots=True)
class WorkspaceBaseline:
    """One tool invocation owns its observations. Never persist these on shared State."""

    owner: Any
    head: str
    outside: dict[str, tuple[int, ...]]
    delegated: set[Path] = field(default_factory=set)


_active_call: ContextVar[WorkspaceBaseline | None] = ContextVar("workspace_call", default=None)


@contextmanager
def dispatch_scope(baseline: WorkspaceBaseline | None) -> Iterator[None]:
    """Child dispatches add their scopes to this call, including parallel branches."""
    token = _active_call.set(baseline)
    try:
        yield
    finally:
        _active_call.reset(token)


def _dispatch_subtree_workspaces(node_type: str) -> list[str]:
    """这次派发能合法产出的目录 —— 子节点**及其可再派的后代**。

    委派面必须是**子树**，不是一层。父派 writing，writing 自己调 postprocess
    出图（`callable_nodes: [postprocess]`，正规路径）——孙辈写自己的目录时，
    父的 permitted 里没有它，于是整轮被判越界回滚。实测代价：

      2026-08-07 ×3  派 hypothesis → 回滚 ['.git', 'literature']
      2026-08-08     派 writing    → 回滚 ['figures/artifacts/visual_brief__…']

    第二条那次，orchestrator 从报错推出"writing 画不了图"，改成自己先派
    postprocess 再派 writing，并把这个绕行写进 scratchpad —— 此后 61:4 的
    派图比例是这一条错误结论的复利，而不是调度心智出了问题。

    闭包取自各 harness 的 `callable_nodes`（静态声明，已有的真相源），不是
    运行时"我派了谁"——后者只能在**发生之后**知道，而守卫的比对发生在工具
    返回之后，孙辈那次登记写在子的 state 上，父永远收不到。

    不变量没有放松：每一层仍只能写自己的目录 + 自己派发期间的子树。writing
    用 shell 往 postprocess/ 里写，在 writing 自己那一层照样被拦。
    """
    seen: list[str] = []
    pending = [str(node_type)]
    visited: set[str] = set()
    while pending:
        current = pending.pop(0)
        if current in visited:
            continue
        visited.add(current)
        owned = _NODE_WORKSPACES.get(current)
        if owned and owned not in seen:
            seen.append(owned)
        for callee in _callable_nodes(current):
            if callee == "*":
                # 全权（只有 _orchestrator 声明它，且它从不作为 callee 出现）。
                # 真出现时不静默放行整棵树 —— 停在这一层，宁可误报也别失守。
                continue
            if callee not in visited:
                pending.append(callee)
    return seen


_CALLABLE_CACHE: dict[str, tuple[str, ...]] = {}


def _callable_nodes(node_type: str) -> tuple[str, ...]:
    """读 harness 声明的 callable_nodes；读不到就当叶子（宁可窄，不可宽）。"""
    if node_type in _CALLABLE_CACHE:
        return _CALLABLE_CACHE[node_type]
    try:
        from core.loader import load_harness

        declared = tuple(str(n) for n in (load_harness(node_type).callable_nodes or []))
    except Exception:
        declared = ()
    _CALLABLE_CACHE[node_type] = declared
    return declared


def note_delegated_workspace(state: Any, node_type: str) -> None:
    """Record delegated output locations for observation only, never as write grants."""
    call = _active_call.get()
    if call is not None and call.owner is state:
        call.delegated.update(Path(p) for p in _dispatch_subtree_workspaces(node_type))


#: Docker 的只读 bind/rootfs 通常报 EROFS，也可能由内核权限报 EPERM/EACCES。
#: 三种都识别，错误翻译不能依赖某个容器运行时的单一措辞。
_DENIED = re.compile(
    r"(?:Permission denied|Operation not permitted|Read-only file system|EACCES|EROFS|errno 13|errno 30)",
    re.IGNORECASE,
)
_EROFS = re.compile(r"(?:Read-only file system|EROFS|errno 30)", re.IGNORECASE)


def explain_permission_denied(state: Any, text: str) -> str | None:
    """把 "Permission denied" 翻译成"这是谁的东西、你该怎么做"。

    进程沙箱（core/sandbox.py）给的原生报错是
    `/bin/sh: ../hypothesis/x: Operation not permitted` —— 位置精确，但
    **读起来像环境问题**：模型接下来多半去试 `chmod +w` 或 `sudo`，
    那是被假原因带偏（反复出现的最贵的一类错误）。

    路径里的 `..` 是相对**工具的 cwd**（节点自己的目录），不是相对工作区根 ——
    锚错了就永远归不出 owner，而这道翻译会静默失效（第一版就是这么写错的）。
    两个锚点都试。

    只在真的命中"工作区里别人的目录"时才加注。系统别处的权限问题原样透传 ——
    用一句错的解释盖住一个真的环境故障，比不解释更糟。
    """
    if not text or not _DENIED.search(text):
        return None
    root_value = getattr(state, "project_worktree", None)
    if root_value is None:
        if _EROFS.search(text):
            writable_dir = working_directory(state, create=False)
            scratch_dir = run_scratch_directory(state)
            return (
                f"目标路径位于只读文件系统（EROFS / errno 30）。"
                f"请将写入与临时文件改放到本节点可写工作目录 `{writable_dir}` 或临时目录 `{scratch_dir}`。"
            )
        return None
    root = Path(root_value)
    owned = str(getattr(state, "workspace_relative_path", "") or "")
    anchors = [Path(getattr(state, "workspace_root", None) or root), root]
    owned_top = Path(owned).parts[0] if owned else ""
    for candidate in re.findall(r"[\w./~-]*[\w-](?:/[\w.-]+)+", text):
        for anchor in anchors:
            path = (Path(candidate) if Path(candidate).is_absolute()
                    else anchor / candidate)
            owner = owning_node_for_path(root, path)
            if owner is None:
                continue
            if owned_top and _NODE_WORKSPACES.get(owner, "").split("/")[0] == owned_top:
                continue                      # 自己的东西，别乱解释
            return (
                f"⛔ `{candidate}` 属于 **{owner}** 节点，这一轮它是只读的 —— "
                f"这不是环境故障，别去 chmod / sudo。\n"
                f"你只能写自己的作用域 `{owned}`。要改 {owner} 的东西：用 "
                f"run_node 起 {owner}，把要求写进 node_inputs 让它自己改。"
            )
    if _EROFS.search(text):
        writable_dir = working_directory(state, create=False)
        scratch_dir = run_scratch_directory(state)
        return (
            f"目标路径位于只读文件系统（EROFS / errno 30）。"
            f"请将写入与临时文件改放到本节点可写工作目录 `{writable_dir}` 或临时目录 `{scratch_dir}`。"
        )
    return None


def capture_before_tool(state: Any) -> WorkspaceBaseline | None:
    """The dispatch owns this observation, including during parallel and nested calls."""
    root_value = getattr(state, "project_worktree", None)
    owned = getattr(state, "workspace_relative_path", None)
    if not root_value or not owned:
        return None
    root = Path(root_value)
    head, dirty = _workspace_status(root)
    outside = _outside_paths(root, dirty, [Path(owned)])
    if sys.platform == "linux" and outside:
        _separate_timestamp_tick(getattr(state, "root", None), outside)
    return WorkspaceBaseline(state, head, outside)


def _separate_timestamp_tick(directory: Path | None, entries: dict[str, tuple[int, ...]]) -> None:
    """Linux may assign a whole clock tick's writes the same inode timestamps.

    Use the kernel's actual file clock, not the higher-resolution process clock.
    Only a collision with a just-observed ctime needs a new tick. The anonymous
    clock file lives in the run directory, outside the research worktree.
    """
    observed = {stamp[-1] for stamp in entries.values() if stamp}
    if not observed:
        return
    with tempfile.TemporaryFile(dir=directory) as clock:
        fd = clock.fileno()
        delay = 0.001
        while os.fstat(fd).st_ctime_ns in observed:
            if delay >= 1:
                raise OSError("Filesystem clock did not advance past the observation")
            time.sleep(delay)
            os.utime(fd)
            delay *= 2


_LEGACY_QUARANTINE = Path(".research/quarantine")


def _outside_paths(
    root: Path, dirty: set[str], permitted: list[Path], previous: Iterable[str] = (),
) -> dict[str, tuple[int, ...]]:
    """Observe directory entries, never the payloads of unrelated research files.

    Retain prior paths in the comparison. An untracked file can disappear and
    a modified file can become clean. A checkpoint alone changes neither entry.
    Metadata changes are signals only. Publication requires an independent digest.
    """
    # Git emits canonical relative names. Compare complete path components
    # without allocating a Path per dirty file on both sides of every tool.
    excluded = {os.path.normcase(str(p)) for p in (*permitted, _LEGACY_QUARANTINE)}
    prefixes = tuple(name + os.sep for name in excluded)
    out = {}
    for item in dirty.union(previous):
        name = os.path.normcase(item)
        if name in excluded or name.startswith(prefixes):
            continue
        try:
            entry = os.lstat(os.path.join(root, item))
        except (FileNotFoundError, NotADirectoryError):
            out[item] = ()
        else:
            out[item] = (
                stat.S_IFMT(entry.st_mode), entry.st_dev, entry.st_ino, entry.st_size,
                entry.st_mtime_ns, entry.st_ctime_ns,
            )
    return out


def record_root_delivery(state: Any, path: Path, data: bytes) -> None:
    """Remember exactly the bytes delivered by this run for its completion checkpoint."""
    if not same_node(state.node_type, "_orchestrator"):
        return
    root = getattr(state, "project_worktree", None)
    name = path.relative_to(Path(root).resolve()).as_posix() if root else path.name
    state.hook_state.setdefault("_project_root_deliveries", {})[name] = hashlib.sha256(data).hexdigest()


def _content_signature(target: Path) -> str:
    """Read bytes only for a concrete delivery or a changed bookkeeping record."""
    try:
        if not stat.S_ISREG(target.lstat().st_mode):
            return "non-regular"
        with target.open("rb") as source:
            return hashlib.file_digest(source, "sha256").hexdigest()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"


def _committed_paths_between(root: Path, base: str, head: str) -> list[str] | None:
    """base..head 之间所有提交碰过的路径；无法确认为快进则返回 None。

    None 与空列表语义不同 —— None = "说不清"，调用方必须按越界处理（回退）；
    空列表 = "确实是快进且没碰任何文件"。fail-closed 写在类型里，不写在注释里。
    """
    if not base or not head:
        return None
    # 必须是快进：base 是 head 的祖先。回退 / 换分支不是"合法推进"。
    code, _ = _git_status(root, "merge-base", "--is-ancestor", base, head)
    if code != 0:
        return None
    code, out = _git_status(root, "diff", "--name-only", "-z", f"{base}..{head}")
    if code != 0:
        return None
    return [item for item in out.split("\0") if item]


def unchanged_since(
    state: Any, relative_path: str, *, since_commit: str | None = None
) -> bool | None:
    """这个文件从 `since_commit` 到此刻有没有被动过（提交的和没提交的都算）。

    → True  = 一个字都没改过
      False = 改过
      None  = **说不清**（不是快进 / git 出错 / 没绑工作区）——
              调用方必须按"不能确认"处理，不许当 True。

    ## 这是给"冻结"用的判据

    现在的冻结是产出方**自己**往 metadata 写 `frozen: true` —— 判据是**自证**：
    想造假改个字段就行。而同一件事 Git 记得更硬：

        冻结 = 这个文件在下游开跑之后一次都没被改过

    要造假得改写历史，而 commit 权限只在平台手里（harness 只能**请求**
    checkpoint，见 request_completion_checkpoint）。**严格更强，而且不需要
    任何"字段名"这个概念** —— 后者正是 2026-08-10 那一夜反复卡住的东西
    （产物在、字段缺/改名 → 判死）。

    ## 为什么是「没改过」而不是「有个冻结时刻」

    "在某时刻被冻结"要么落一个时间戳（又一份可篡改的自证），要么落一份
    登记表（又一个真相源）。而下游真正关心的是**一句话**：
    我开跑之后，这份预注册还是不是我当时看到的那份。这句话 Git 直接能答。

    `since_commit` 缺省取 `_project_workspace_expected_head` —— 本 run 绑定
    工作区时记下的 HEAD，也就是"我开跑时看到的世界"。
    """
    root_value = getattr(state, "project_worktree", None)
    if root_value is None:
        return None
    root = Path(root_value)
    base = str(
        since_commit
        or getattr(state, "hook_state", {}).get("_project_workspace_expected_head")
        or ""
    ).strip()
    if not base:
        return None
    rel = str(relative_path).strip()
    if not rel:
        return None

    code, head = _git_status(root, "rev-parse", "HEAD")
    if code != 0:
        return None
    head = head.strip()

    # 必须是快进：回退 / 换分支不是"合法推进"，说不清就说不清。
    code, _ = _git_status(root, "merge-base", "--is-ancestor", base, head)
    if code != 0:
        return None

    code, committed = _git_status(
        root, "diff", "--name-only", "-z", f"{base}..{head}", "--", rel
    )
    if code != 0:
        return None
    if [item for item in committed.split("\0") if item]:
        return False

    # 未提交的改动同样算"改过" —— 只看提交历史，会把正在被编辑的文件判成冻结。
    code, dirty = _git_status(
        root, "status", "--porcelain=v1", "--untracked-files=all", "--", rel
    )
    if code != 0:
        return None
    return not dirty.strip()


def enforce_after_tool(
    state: Any, tool_name: str, baseline: WorkspaceBaseline | None = None,
) -> dict[str, Any] | None:
    """事后**见证**：报告这一次工具调用的越界写与 HEAD 变化。只报告。

    墙在别处（core/sandbox.py 的进程沙箱 + dangerous_commands 的 git 闸 +
    平台 checkpoint 的 head 校验）。这里没有任何回退 / 隔离 / 删除能力 ——
    "解释不了"不构成销毁的授权，这个教训用真数据付过两次学费
    （2026-08-11、2026-08-13，见模块 docstring）。

    返回 None（无事）或 {"paths": [...], "note": str}（有越界写的证据，
    调用方把 note 附进工具结果让模型看到）；或 {"witness_unavailable": True,
    "paths": [], "note": str}（调用前快照缺席 → 「本次无越界」**算不出来**）。

    为什么缺 baseline 不能返 None：None 在调用方读作「本次无越界」。快照没拍成
    时这是个假值 —— 账上会写着「见证过、干净」，而实际是「没见证」。派发口
    （core/tool_registry）在快照崩了时照跑工具、结果附 `workspace_witness_failed`；
    这里是它的对称面：after 端如实报「无见证」而不是报空集。两件事一条规则。
    """
    root_value = getattr(state, "project_worktree", None)
    owned_value = str(getattr(state, "workspace_relative_path", "") or "")
    if root_value is None or not owned_value:
        return None
    root = Path(root_value)
    if baseline and baseline.owner is not state:
        raise ValueError("Workspace observation belongs to another run")

    # ── HEAD：快进 = 平台的 checkpoint 权威在干活，抬基线；其余留证据 ──────
    #
    # 模型自己造不出提交：git 写命令在闸口硬拒（#389/#392），沙箱的可写面又
    # 不含 `.git`。所以"是不是快进"就够分类了 —— 不再需要"这个提交碰的路径
    # 在不在我派发过的子树里"那套 run 级委派记账（它曾经是误删实验数据的
    # 推断链条的一环）。
    expected_head = baseline.head if baseline else state.hook_state.get("_project_workspace_expected_head")
    actual_head, dirty = _workspace_status(root)
    if expected_head and actual_head != expected_head:
        committed = _committed_paths_between(root, expected_head, actual_head)
        state.hook_state["_project_workspace_expected_head"] = actual_head
        if committed is None:
            state.append_transcript(
                "workspace_head_changed_unattributed",
                previous=expected_head,
                current=actual_head,
                note="HEAD 变了且不是快进（或读不出来）；已留证据、未动任何文件。"
                     "提交权限由命令闸口 + 平台 checkpoint 权威判定。",
            )
        else:
            state.append_transcript(
                "workspace_head_advanced",
                previous=expected_head,
                current=actual_head,
                paths=committed[:50],
                note="平台 checkpoint 权威推进 HEAD（快进）。",
            )

    # ── 越界写：新出现的才是这一次调用的证据；报告，不动 ──────────────────
    if baseline is None:
        # capture 没跑成 → 归因不了。不误报（没有 paths），也不假报「干净」：
        # 如实说这一次没见证。
        return {
            "witness_unavailable": True,
            "paths": [],
            "note": (
                "本次调用没有越界见证：调用前的工作区快照缺席，"
                "「这次有没有在作用域外写东西」算不出来 —— 不是「没有越界」。"
            ),
        }
    outside_now = _outside_paths(root, dirty, [Path(owned_value), *baseline.delegated], baseline.outside)
    fresh = sorted(item for item, version in outside_now.items() if baseline.outside.get(item) != version)
    # Host lifecycle tools legitimately update runtime bookkeeping outside a
    # node's research directory. Preserve those observed signatures for platform
    # telemetry without blaming the author or asking it to repair control data.
    bookkeeping = [item for item in fresh if classify_project_path(item) == BOOKKEEPING]
    if bookkeeping:
        state.append_transcript(
            "workspace_changed", tool_name=tool_name, node_type=state.node_type,
            run_id=state.run_id, workspace_prefix=".research", paths=bookkeeping,
            files_changed=len(bookkeeping), internal_only=True,
            file_stats=[{"path": item, "after_signature": _content_signature(root / item)}
                        for item in bookkeeping],
        )
    fresh = [item for item in fresh if classify_project_path(item) != BOOKKEEPING]
    deliveries = state.hook_state.get("_project_root_deliveries", {})
    delivered = [item for item in fresh
                 if item in deliveries and _content_signature(root / item) == deliveries[item]]
    if delivered:
        state.append_transcript(
            "workspace_changed", tool_name=tool_name, node_type=state.node_type, run_id=state.run_id,
            workspace_prefix=owned_value, paths=delivered, files_changed=len(delivered),
        )
        fresh = [item for item in fresh if item not in delivered]
    if not fresh:
        return None
    owners = {item: owning_node_for_path(root, root / item) for item in fresh}
    note = (
        f"⚠️ 本次调用前后，作用域 `{owned_value}` 之外的 {len(fresh)} 个路径观测到文件状态变化"
        f"（{', '.join(fresh[:5])}{'…' if len(fresh) > 5 else ''}）。"
        "该差分的写入者未归因。已保存观察记录，平台未回退文件。"
    )
    state.append_transcript(
        "workspace_out_of_scope_writes",
        tool_name=tool_name,
        node_type=state.node_type,
        owned_path=owned_value,
        paths=fresh[:50],
        owners={k: v for k, v in owners.items() if v},
        note=note,
    )
    return {"paths": fresh, "note": note}


def _workspace_status(root: Path, *paths: str) -> tuple[str, set[str]]:
    """Read HEAD and dirty paths together. Report both sides of a move.

    With renames disabled porcelain v2 has one NUL-terminated record per
    path. Split only the fixed fields so spaces and newlines are literal.
    """
    options = ("--literal-pathspecs",) if paths else ()
    raw = _git(root, *options, "status", "--porcelain=v2", "--branch", "--no-ahead-behind",
               "--no-renames", "--untracked-files=all", "-z", "--", *paths)
    head = None
    dirty = set()
    for record in raw.split("\0"):
        if record.startswith("# branch.oid "):
            head = record.removeprefix("# branch.oid ")
        elif record and not record.startswith("# "):
            fields = {"1": 8, "u": 10, "?": 1}.get(record[0])
            if fields is None:
                raise ProjectWorkspaceError("Unrecognized Git status record")
            dirty.add(record.split(" ", fields)[fields])
    if not head or head == "(initial)":
        raise ProjectWorkspaceError("Missing workspace HEAD")
    return head, dirty


def _oversized_placeholder(path: str, size: int, mtime_ns: int) -> str:
    """超限文件在影子 tree 里的替身 —— 只记身份，不记内容。

    身份里必须带 size+mtime：替身内容不变就等于"这个文件没动过"，一份每步
    追加的模拟日志会因此彻底隐形。
    """
    return (
        f"[未观测内容：{size} 字节，超过 {_MAX_OBSERVED_BLOB_BYTES} 字节的观测上限]\n"
        f"path={path}\nsize={size}\nmtime_ns={mtime_ns}\n"
    )


def _index_placeholders(root: Path, env: dict[str, str], files: list[tuple[str, int, int]]) -> None:
    """Batch synthetic blobs without reading large files or applying Git filters."""
    with tempfile.TemporaryDirectory() as directory:
        inputs = []
        for index, (path, size, mtime_ns) in enumerate(files):
            source = Path(directory) / str(index)
            source.write_bytes(_oversized_placeholder(path, size, mtime_ns).encode("utf-8"))
            # --stdin-paths reads one optionally C-quoted filename per line.
            inputs.append(json.dumps(source.as_posix(), ensure_ascii=False) + "\n")
        blobs = _git(root, "hash-object", "-w", "--no-filters", "--stdin-paths",
                     stdin="".join(inputs)).splitlines()
    entries = "".join(f"100644 {oid}\t{path}\0"
                      for oid, (path, _, _) in zip(blobs, files, strict=True))
    _git(root, "update-index", "-z", "--index-info", stdin=entries, env=env)


def _workspace_tree(state: Any, root: Path, *paths: str) -> str:
    """把这个节点目录的**当前内容**写成一个 Git tree，返回 OID。

    ## 为什么要绕这一手

    Git 只会拿 HEAD（或另一个 tree）跟工作区比。而"这一次工具调用改了什么"
    要比的是**上一次观测**与现在 —— 上一次观测的内容在 Git 里没有名字，比不
    了。把每次观测都落成一个 tree，它就有名字了，`git diff <上次> <这次>` 就
    是精确答案：新建、删除、改名、二进制、模式位全由 Git 判，不在 Python 里
    再实现一遍 diff。

    tree 的 OID 顺带就是内容指纹（内容寻址），旧那套"status + patch + 逐文件
    sha256"的手工摘要连同它的未跟踪文件补算一起删掉了。

    索引写在 run 自己的目录里，不碰仓库真索引：平台的 checkpoint 随时可能在
    同一个 worktree 上 `git add`，两边抢 index.lock 会把科研工作弄挂。索引跨
    调用保留还让 Git 能靠 stat 跳过没动过的文件，不必每次重读整个目录。
    """
    index = Path(getattr(state, "root", root)) / ".workspace-index"
    index.parent.mkdir(parents=True, exist_ok=True)
    env = {"GIT_INDEX_FILE": str(index)}
    listing = _git(
        root, "--literal-pathspecs", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *paths
    )
    tracked: list[str] = []
    oversized: list[tuple[str, int, int]] = []
    for path in (item for item in listing.split("\0") if item):
        target = root / path
        try:
            if target.is_symlink():
                tracked.append(path)
                continue
            stat = target.stat()
        except OSError:
            continue      # 读不到就当不在场；见证不为一个消失的文件报错
        if stat.st_size <= _MAX_OBSERVED_BLOB_BYTES:
            tracked.append(path)
        else:
            oversized.append((path, stat.st_size, stat.st_mtime_ns))
    # 上一次留下的条目里，这次已经不在场的必须清掉，否则删除永远出不来
    # （tree 里还挂着那个文件）。用"删差集"而不是"清空重建"：索引保留着
    # stat 缓存，没动过的文件 Git 就不必再读一遍内容 —— 一个上万文件的
    # experiment 目录，两者是每次工具调用都全量重哈希与几乎零成本的差别。
    present = {*tracked, *(path for path, _, _ in oversized)}
    gone = sorted(
        item
        for item in _git(root, "ls-files", "-z", env=env).split("\0")
        if item and item not in present
    )
    if gone:
        _git(
            root, "update-index", "--force-remove", "-z", "--stdin",
            stdin="\0".join(gone) + "\0", env=env,
        )
    if tracked:
        _git(
            root, "update-index", "--add", "-z", "--stdin",
            stdin="\0".join(tracked) + "\0", env=env,
        )
    if oversized:
        _index_placeholders(root, env, oversized)
    return _git(root, "write-tree", env=env).strip()


def _numstat(raw: str) -> list[tuple[str, int, int]]:
    """`git diff --numstat -z` → [(path, +行, -行)]。二进制给 "-"，记 0。"""
    out: list[tuple[str, int, int]] = []
    fields = raw.split("\0")
    index = 0
    while index < len(fields):
        field = fields[index]
        index += 1
        if not field:
            continue
        parts = field.split("\t")
        if len(parts) < 3:
            continue
        adds, dels, path = parts[0], parts[1], parts[2]
        if not path:                       # 改名/复制：源和目标各占一条后续记录
            if index + 1 >= len(fields):
                break
            path = fields[index + 1]
            index += 2
        out.append((
            path,
            int(adds) if adds.isdigit() else 0,
            int(dels) if dels.isdigit() else 0,
        ))
    return out


_STATUS_WORDS = {"A": "added", "D": "deleted", "M": "modified", "T": "modified"}


def _name_status(raw: str) -> dict[str, str]:
    """`git diff --name-status -z` → {path: added|modified|deleted|renamed}。

    卡片上"Edited"与"Created"是两句不同的话。让 Git 说，别让 UI 从 ±行数猜
    （`-0` 既可能是新建也可能是纯追加）。
    """
    out: dict[str, str] = {}
    fields = raw.split("\0")
    index = 0
    while index < len(fields):
        code = fields[index]
        index += 1
        if not code:
            continue
        if code[0] in {"R", "C"}:
            if index + 1 >= len(fields):
                break
            out[fields[index + 1]] = "renamed"
            index += 2
            continue
        if index >= len(fields):
            break
        out[fields[index]] = _STATUS_WORDS.get(code[0], "modified")
        index += 1
    return out


def _cut_section(section: list[str], allowance: int) -> tuple[str, bool]:
    """Bound a file section including its header and truncation marker.

    Complete file identities remain in ``paths`` even when their headers no
    longer fit. Headers are not exempt from the total UTF-8 byte budget.
    """
    text = "\n".join(section)
    encoded = text.encode("utf-8", "replace")
    allowance = max(allowance, 0)
    if len(encoded) <= allowance:
        return text, False
    marker = "\n … 这个文件的 diff 过长，已截断（完整内容在 Project Git 里）".encode("utf-8")
    if allowance <= len(marker):
        return marker[:allowance].decode("utf-8", "ignore"), True
    prefix = encoded[:allowance - len(marker)].decode("utf-8", "ignore")
    if "\n" in prefix:
        prefix = prefix.rsplit("\n", 1)[0]
    return prefix + marker.decode("utf-8"), True


def _bounded_patch(patch: str) -> tuple[str, bool]:
    """单文件先限额、总量再限额，截了就如实说截了。

    不限额的话，一次观测能把几 MB 正文塞进 transcript 和事件库；静默截断则
    会让读者把"截断处"当成"改动到此为止"。两个都不行。
    """
    if not patch.strip():
        return "", False
    sections: list[list[str]] = []
    current: list[str] = []
    for line in patch.splitlines():
        if line.startswith("diff --git ") and current:
            sections.append(current)
            current = []
        current.append(line)
    if current:
        sections.append(current)
    kept: list[str] = []
    truncated = False
    budget = _MAX_PATCH_BYTES
    for section in sections:
        separator = 1 if kept else 0
        if budget <= separator:
            truncated = True
            break
        text, cut = _cut_section(section, min(_MAX_FILE_PATCH_BYTES, budget - separator))
        truncated = truncated or cut
        kept.append(text)
        budget -= len(text.encode("utf-8", "replace")) + separator
    return "\n".join(kept), truncated


def _diff_facts(root: Path, base: str, tree: str, *paths: str) -> dict[str, Any]:
    """base → tree 之间，这个节点目录里发生的全部事实。"""
    stats = _numstat(_git(root, "--literal-pathspecs", "diff", "--numstat", "-z", base, tree, "--", *paths))
    statuses = _name_status(
        _git(root, "--literal-pathspecs", "diff", "--name-status", "-z", base, tree, "--", *paths)
    )
    patch, truncated = _bounded_patch(
        _git(root, "--literal-pathspecs", "diff", "--no-ext-diff", "--unified=3", base, tree, "--", *paths)
    )
    return {
        "paths": sorted(path for path, _, _ in stats),
        "files_changed": len(stats),
        "additions": sum(adds for _, adds, _ in stats),
        "deletions": sum(dels for _, _, dels in stats),
        "file_stats": [
            {
                "path": path,
                "additions": adds,
                "deletions": dels,
                "status": statuses.get(path, "modified"),
            }
            for path, adds, dels in sorted(stats)[:50]
        ],
        "patch": patch,
        "patch_truncated": truncated,
    }


def workspace_snapshot(state: Any) -> dict[str, Any] | None:
    """这个 run 到目前为止**一共**改了什么（对 HEAD）—— checkpoint 的口径。

    平台按 `paths` 提交，所以这里的路径必须来自 `git status`（工作区对 HEAD
    的脏路径），不能来自 diff：两者在"平台刚 checkpoint 完"这种时刻会分叉。
    """
    root_value = getattr(state, "project_worktree", None)
    relative = str(getattr(state, "workspace_relative_path", "") or "")
    if root_value is None or not relative:
        return None
    root = Path(root_value)
    selected = [relative]
    for name, digest in state.hook_state.get("_project_root_deliveries", {}).items():
        target = root / name
        if (ordinary_workspace_file(root, target) and target.is_file()
                and _content_signature(target) == digest):
            selected.append(name)
    _, dirty = _workspace_status(root, *selected)
    paths = sorted(dirty)
    if not paths:
        return None
    tree = _workspace_tree(state, root, *selected)
    facts = _diff_facts(root, "HEAD", tree, *selected)
    return {
        "workspace_root": str(root),
        "workspace_prefix": relative,
        "paths": paths,
        "files_changed": len(paths),
        "additions": facts["additions"],
        "deletions": facts["deletions"],
        "fingerprint": tree,
    }


def workspace_delta(state: Any) -> dict[str, Any] | None:
    """自**上一次观测**以来这个节点目录变了什么。没变则 None。

    ## 为什么不是"对 HEAD"

    对 HEAD 比回答的是"这个节点至今一共改了多少"。把那个数挂在一次工具调用
    旁边就是说谎：2026-08-17 用户的截图里，写了 6 个文件的那一步显示
    "Edited 14 files +1869"，因为上一步的 8 个文件对 HEAD 仍然是脏的，被整个
    又数了一遍。卡片问的是"这一次干了什么"，答案只能来自"上一次观测 ↔ 现在"。

    顺带解决了另一半：新建的未跟踪文件对 `git diff HEAD` 是不可见的（旧代码
    因此手工补算行数，而 patch 那边是空的）—— 走影子 tree 之后它们就是普通的
    新增文件，diff 正文自然有内容，这正是截图里那一整批 `+N -0` 的文件。
    """
    root_value = getattr(state, "project_worktree", None)
    relative = str(getattr(state, "workspace_relative_path", "") or "")
    if root_value is None or not relative:
        return None
    root = Path(root_value)
    tree = _workspace_tree(state, root, relative)
    baseline = str(state.hook_state.get(_BASELINE_TREE_KEY) or "")
    if baseline == tree:
        return None
    state.hook_state[_BASELINE_TREE_KEY] = tree
    state.hook_state[FINGERPRINT_KEY] = tree
    facts = _diff_facts(root, baseline or "HEAD", tree, relative)
    if not facts["files_changed"]:
        return None
    facts.update({
        "workspace_root": str(root),
        "workspace_prefix": relative,
        "fingerprint": tree,
    })
    return facts


#: 平台自己的记账目录 —— 不是研究产物。
#:
#: `.research/` 装的是运行时内务：上下文压缩审计（compression_log）、
#: run manifest、资源画像…… 它们**确实**是工作区里的真实改动，但对"这个
#: 研究做了什么"零信息。判据放在这一层（产生事实的地方）算一次，UI 只读
#: 结论 —— 别在前端再写一份同义的名单（那就是两个会各自演化的真相）。
_INTERNAL_WORKSPACE_PREFIXES = (".research/",)


def _is_internal_bookkeeping(path: str) -> bool:
    return path.startswith(_INTERNAL_WORKSPACE_PREFIXES)


# ── 一个 Project 路径属于哪一类（#973，wangd 2026-10-21 裁决）──────────────
#
# 用户说「不要修改文件」那次（2026-09-12），实际新增了 24 个 Project 文件，而最终
# 回复和 Reviewer 都说「未修改文件」。那 24 个全是 experiment / reviewer 自己目录
# 里的证据 —— 用户的源码一个字没动。「没改源码」被简写成了「没改文件」，而当时
# 唯一的判据只认 `.research/`，节点证据反而全被算成「用户文件」。
#
# 对账时按前缀分三类。写入授权另查目标是否已存在，不能把目录归属当成文件归属。
#   用户源文件  不属于任何节点作用域、也不是 .research 的路径（项目根的普通文件、
#               用户带进来的源码）。只读约束下禁写。
#   节点证据    某个节点 `workspace_prefix` 下的路径（_NODE_WORKSPACES 表，
#               含扩展节点的 runs/extensions/）。只读约束下只可新建，照数。
#   .research   平台记账（_INTERNAL_WORKSPACE_PREFIXES）。照写，照数。
# run 目录里的东西（scratch、transcript、运行日志）不在 Project 里，根本不进这三类。
USER_SOURCE = "user_source"
NODE_EVIDENCE = "node_evidence"
BOOKKEEPING = "bookkeeping"


def node_prefix_of(path: str) -> str | None:
    """这条 Project 相对路径落在哪个节点的作用域里；不在任何作用域里返回 None。"""
    rel = Path(str(path or "").strip()).as_posix().lstrip("/")
    if rel.startswith("./"):
        rel = rel[2:]
    if not rel or rel == ".":
        return None
    for owned in dict.fromkeys(_NODE_WORKSPACES.values()):
        if rel == owned or rel.startswith(owned.rstrip("/") + "/"):
            return owned
    if rel.startswith("runs/extensions/"):
        return "runs/extensions"
    return None


def classify_project_path(path: str) -> str:
    """一条 Project 相对路径属于哪一类：USER_SOURCE / NODE_EVIDENCE / BOOKKEEPING。"""
    rel = Path(str(path or "").strip()).as_posix().lstrip("/")
    if _is_internal_bookkeeping(rel):
        return BOOKKEEPING
    if node_prefix_of(rel) is not None:
        return NODE_EVIDENCE
    return USER_SOURCE


@contextmanager
def observe_shared_file_write(state: Any, tool_name: str):
    """Witness one file-tool invocation inside its existing workspace write lease.

    Another session can have edited the same folder since the last observation.
    Using that old tree as this tool's baseline attributes its edits to us.
    """
    root = getattr(state, "project_worktree", None)
    relative = getattr(state, "workspace_relative_path", None)
    if not root or not relative:
        yield
        return
    try:
        before = _workspace_tree(state, Path(root), str(relative))
    except Exception as exc:
        before = None
        try:
            state.append_transcript("workspace_observation_failed", tool_name=tool_name,
                                    error=type(exc).__name__)
        except Exception:
            pass
    try:
        yield
    finally:
        if before:
            state.hook_state[_BASELINE_TREE_KEY] = before
            observe_after_tool(state, tool_name)


def observe_after_tool(state: Any, tool_name: str) -> dict[str, Any] | None:
    """Emit one transcript event when a tool changed managed Project files."""
    try:
        delta = workspace_delta(state)
        if delta is None:
            return None
        state.append_transcript(
            "workspace_changed",
            tool_name=tool_name,
            node_type=state.node_type,
            run_id=state.run_id,
            workspace_prefix=delta["workspace_prefix"],
            paths=delta["paths"],
            files_changed=delta["files_changed"],
            additions=delta["additions"],
            deletions=delta["deletions"],
            file_stats=delta["file_stats"],
            patch=delta["patch"],
            patch_truncated=delta["patch_truncated"],
            fingerprint=delta["fingerprint"],
            # 这次改动是不是**纯**内务（全部落在 .research/ 里）。整批都是
            # 记账时，UI 不必为它画一张"Edited 2 files"的卡 —— 实测一个会话
            # 里 compression_log 被改了 16 次，用户问"这个是干嘛的"。
            # 混合改动照原样呈现：真产物在里面，不能因为夹了内务就少报。
            internal_only=all(
                _is_internal_bookkeeping(p) for p in (delta["paths"] or [])
            ) and bool(delta["paths"]),
        )
        return delta
    except Exception as exc:  # observation must never break scientific work
        try:
            state.append_transcript(
                "workspace_observation_failed",
                tool_name=tool_name,
                error=f"{type(exc).__name__}: {exc}"[:500],
            )
        except Exception:
            pass
        return None


def request_completion_checkpoint(state: Any, status: str) -> dict[str, Any] | None:
    """Ask the owning Platform to checkpoint a completed node's dirty paths."""
    if getattr(state, "node_type", None) == "editor":
        # A private candidate cannot request publication of pending knowledge.
        return None
    from core.workspace_runtime import identity
    from core.workspace_files import recover
    recover(state)
    root = getattr(state, "project_worktree", None)
    if root is not None:
        # Project knowledge is a workspace view, checkpointed independently of
        # the scientific owner that happened to produce it.
        raw = _git(Path(root), "status", "--porcelain=v1", "--untracked-files=all", "-z",
                   "--", ".research/knowledge")
        knowledge_paths = [entry[3:] for entry in raw.split("\0") if len(entry) > 3]
        if knowledge_paths:
            state.append_transcript("workspace_checkpoint_requested", node_type="knowledge",
                run_id=state.run_id, run_status=status, workspace_prefix=".research/knowledge",
                paths=knowledge_paths, expected_head_commit=state.hook_state.get("_project_workspace_expected_head"),
                workspace_id=identity(state).get("workspace_id"))
    snapshot = workspace_snapshot(state)
    if snapshot is None:
        return None
    state.append_transcript(
        "workspace_checkpoint_requested",
        node_type=state.node_type,
        run_id=state.run_id,
        run_status=status,
        workspace_prefix=snapshot["workspace_prefix"],
        paths=snapshot["paths"],
        files_changed=snapshot["files_changed"],
        additions=snapshot["additions"],
        deletions=snapshot["deletions"],
        fingerprint=snapshot["fingerprint"],
        expected_head_commit=state.hook_state.get("_project_workspace_expected_head"),
        workspace_id=identity(state).get("workspace_id"),
        root_file_hashes={path: digest for path, digest in state.hook_state.get("_project_root_deliveries", {}).items()
                          if path in snapshot["paths"]},
    )
    return snapshot
