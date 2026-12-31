"""Git-native, portable research Project repositories.

The repository is the durable content authority.  Database rows remain useful
query projections, but a Project revision is not publishable unless it is
backed by a Git commit.  Conversations attach to the current project workspace. Independent research
branches are explicit; publication records approved paths separately from drafts.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass

from app.services.harness_imports import HarnessNotImportable, ensure_harness_importable, harness_module
from pathlib import Path, PurePosixPath
from typing import IO, Any

import yaml

from app.config import data_root, settings
from app.services import frozen_register
from app.services.harness_contract import (
    HarnessContractUnavailable,
    ledger_module,
    materials_module,
)
from app.services.say import SaidToAPerson


log = logging.getLogger(__name__)


def _materials_if_available():
    """材料模块，取不到就返回 None。

    分档的理由：`materials` 有两类调用点，failure 的代价差一个数量级。

      · **本职工作**（上传落盘 `place`）—— 取不到就该硬失败，说清是 harness
        checkout 没配好。默默不做等于回执说"存好了"而盘上什么都没有。
      · **顺手修复**（`materialize` 补字节、`file_tree` 端出材料行）—— 这些挂在
        建会话、发布、列文件这些主路径上。让一个没配 `HARNESS_ROOT` 的部署
        连会话都开不出来，是把一道次要能力的缺席升级成主路径全损。

    所以这里给后一类一个出口，而且**不静默**：吵一声，让缺配置这件事看得见。
    """
    try:
        return materials_module()
    except HarnessContractUnavailable as exc:
        log.warning(
            "用户交来的文件这一层不可用（%s）—— 材料不会被补齐或列出。"
            "这台部署要配 HARNESS_ROOT 指向 harness checkout。", exc,
        )
        return None


def _chunk_paths_for_argv(paths: list[str], *, max_bytes: int = 200_000) -> Iterator[list[str]]:
    """把路径列表切成能安全放进一条命令行的批。

    checkpoint 的路径数量没有上限（见 `_validate_checkpoint_paths` 内注释），
    但 `git status/add -- <paths...>` 把路径拼进 argv，几千条就会顶到
    ARG_MAX。这是实现细节，不许变成用户可见的失败 —— 分批调用，git 的
    staging 与 status 都是可累积的，语义不变。
    """
    batch: list[str] = []
    batch_bytes = 0
    for path in paths:
        size = len(path.encode("utf-8")) + 1
        if batch and batch_bytes + size > max_bytes:
            yield batch
            batch = []
            batch_bytes = 0
        batch.append(path)
        batch_bytes += size
    if batch:
        yield batch


PROJECT_SCHEMA_VERSION = 2
DEFAULT_BRANCH = "main"


def _refuse_the_event_loop_thread(operation: str) -> None:
    """仓库 I/O 不许跑在事件循环线程上 —— 慢要响，不许静默拖垮所有人。

    这个类的每个方法都是同步的（子进程 + 读盘），而它的调用方几乎全是 async
    处理器。此前的做法是"在调用点记得 `to_thread`"，那是一份名单：漏一处，
    整台后端就以那一处的耗时为量子停摆（2026-09-09 node20：会话列表 5 秒一
    轮询，每次 35 秒，摄取停了 13 分钟）。判据放在唯一的出口这里，漏掉的调用
    点当场报错，而不是变慢。合法的路只有一条：`run_in_repository_thread`。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    raise ProjectRepositoryError(
        f"git {operation} was invoked on the event loop thread; "
        "repository I/O must go through run_in_repository_thread()"
    )


async def run_in_repository_thread(fn, /, *args, **kwargs):
    """在工作线程里跑一个仓库方法 —— async 调用方唯一的入口。"""
    return await asyncio.to_thread(fn, *args, **kwargs)


#: git 子进程的 locale：消息钉在 C，于是 git 的提示/警告全是 ASCII 英文。
#:
#: 2026-10-29 lujy 的会话诊断包（中文 Windows 11，ScienceMate 0.5.8）：git 把本地化消息
#: 按控制台代码页（CP936）写出来，`subprocess.run(text=True)` 按本机 locale 解码，
#: Windows 上读管道的线程在 0xb0 上 UnicodeDecodeError 死掉、那条流还成 None，`_git`
#: 在 `.strip()` 上 AttributeError —— GET …/sessions/<id>/changes 连续 500 了 36 次。
#: git 写的**路径**永远是 UTF-8 字节、与 locale 无关；会随 locale 变的只有消息。
#: 调用方按次传的 env 叠在这上面，所以一条调用要别的 locale 仍然可以自己说。
_GIT_LOCALE: dict[str, str] = {"LC_ALL": "C", "LANG": "C"}


def _run_git(
    argv: Sequence[str], *, cwd: Path, env: dict[str, str] | None, timeout: float
) -> subprocess.CompletedProcess[str]:
    """跑一条 git：输出**按 UTF-8 解码**，解不出的字节换 U+FFFD，两条流永不为 None。

    不用 `text=True` —— 那是按本机 locale 解码；同一条教训打包器那边踩过一次
    （`scripts/package/git_tracked.py`：cp1252 构建机把中文路径解成不存在的文件）。
    `errors="replace"` 是第二道：locale 已钉成 C，但 hook、凭据助手、别的 git 子命令
    仍可能按别的代码页写字节 —— 一个替换字符比一个 500 好。调用方拿到的 stdout /
    stderr 一定是 str：CPython（Windows）的读管道线程死掉时会把那条流还成 None，
    这里补成空串，`.strip()` 不再有机会炸。OSError / TimeoutExpired 原样抛给调用方。
    """
    result = subprocess.run(
        list(argv),
        cwd=cwd,
        env={**os.environ, **_GIT_LOCALE, **(env or {})},
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=timeout,
    )
    if result.stdout is None:
        result.stdout = ""
    if result.stderr is None:
        result.stderr = ""
    return result


_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

#: 这台机器上一条路径能有多长。**Windows 是硬预算**：文件 260、目录 260−12=248
#: （`CreateDirectory` 要给目录里的 8.3 文件名留位置）。用模块级标志而不是现读
#: `os.name`，是为了让「Windows 上会怎样」在任何宿主上都测得了 —— 同
#: `core.data_provenance._WINDOWS` 的做法。
_WINDOWS = os.name == "nt"

#: 短名取多少位十六进制。48 bit：一个数据根里几万个会话的碰撞概率也在 1e-7
#: 量级，而**碰撞不会静默** —— 建工作树时会当场发现那里已经是别的会话
#: （见 `create_session_worktree` 的分支核对）。
_WORKTREE_DIR_HEX = 12


def _worktree_dir_name(identifier: str) -> str:
    r"""身份 → **工作树那棵树里**的目录名。

    ## 为什么可以改名

    目录是**地址**，不是身份。这条在本仓库早有明文（`core/worker_addressing.py`：
    「身份与地址是两回事：地址可以因为长度限制被挪走，身份不会变」），而工作树
    这边本来就是这么长的：lane 的身份从**分支名**现算（`open_child_lanes` 读
    `refs/heads/lane/<session>/<lane>`），没有一处从目录名反推 id。
    启动闸 `_refuse_to_serve_where_the_data_is_not` 比的也是**根**
    （`Path(p).parent.parent`），不是叶子名。

    ## 为什么必须改名（Windows）

    2026-09-10 真机（9800x3d，非管理员 Win11，`LongPathsEnabled=0`）：平台的会话
    在 init 那一步就崩，

        [WinError 206] The filename or extension is too long:
        …\afs\project-worktrees\<uuid36>\<uuid36>\.research\runtime\runs\
        orchestrator__<uuid36>__session__<uuid36>\artifacts        ← 255 字符

    255 > 248。同一个数据根里最深的文件已经 258。病根是**同一对 id 在这条路径里
    各出现两次**，光目录名就吃掉 226 字符里的 145。

    当时测得 run 目录下最深的尾巴有 24
    （`messages_checkpoint.json`），工作树根下最深 ~92
    （`experiments/execution_envelope__sha256_<hex>.json`）。把工作树那
    两级从 36 砍到 12 就够（−48）：255→207、258→210，两头都留出余量。
    因此**不动** `orchestrator__<p>__session__<s>`（那是 run 的身份，改它要迁移
    存量），也不动仓库树。新增的连续研究快照、工具回执和写入时的暂存文件
    还要经过 contexts/<64hex>/，由 conversation_store 在 I/O 入口统一使用
    Windows 扩展路径，不再依赖这里省下的长度。

    ## 为什么 POSIX 原样

    那里没有预算问题（4096），而给活着的工作树改名要 `git worktree repair`
    ——拿一次真实的迁移风险去换零收益。路径预算是 OS 的性质，这就是一条 OS
    接缝，和 `core.paths.default_home()` 同一形状。
    """
    if not _WINDOWS:
        return identifier
    return hashlib.sha256(identifier.encode("utf-8")).hexdigest()[:_WORKTREE_DIR_HEX]
_MIME_EXTENSIONS = {
    "application/json": ".json",
    "application/pdf": ".pdf",
    "text/csv": ".csv",
    "text/markdown": ".md",
    "text/plain": ".txt",
    "text/x-bibtex": ".bib",
    "text/x-tex": ".tex",
}
_ARTIFACT_DIRECTORIES = {
    "survey_report": "literature",
    "literature_index": "literature",
    "research_plan": "plans",
    "hypothesis_innovation_report": "plans",
    "analysis_research_overview": "plans",
    "hypothesis_research_overview": "plans",  # historical artifacts keep their paths
    "pre_registration": "preregistrations",
    "experiment_log": "experiments",
    "clean_results": "experiments",
    "analysis_report": "analyses",
    "figure": "figures",
    "figure_package": "figures",
    "paper_outline": "manuscripts",
    "paper_draft": "manuscripts",
    "paper_tex": "manuscripts",
    "paper_pdf": "manuscripts",
    "manuscript": "manuscripts",
    "writing_preflight_plan": "manuscripts",
    "review_report": "reviews",
    "review_critique": "reviews",
    "dataset": "datasets",
    "data_profile": "datasets",
    "data_pipeline": "datasets",
    "code": "code",
}

# Stable Project v2 collaboration roots: node type → the directory it owns.
# Node packages remain free to choose the structure *inside* their own
# directory; the Platform owns only this top-level boundary and Git lifecycle.
#
# 这是 harness `core.project_workspace._NODE_WORKSPACES` 的**镜像**：后端进程不
# import harness core，所以建仓与 checkpoint 闸需要自己的一份。两份分叉的后果
# 是静默的（节点写盘被判越界，而报错指向"越界"不指向"两张表对不上"），
# `tests/test_node_workspaces_match_the_harness.py` 把两边钉在同一张表上。
# Lightweight backend mirror of core.naming.NODE_ALIASES, checked with the
# ownership table contract. Reading a Git trailer never rewrites that evidence.
NODE_TYPE_ALIASES = {"hypothesis": "analysis"}

NODE_WORKSPACES: dict[str, str] = {
    "literature": "literature",
    "analysis": "plan",
    "data": "data",
    "experiment": "experiments",
    "observation": "observation",
    # 推导：第三种证据模态（与 experiment 干预式、observation 检视式并列）。
    # 它是 producing 节点，产 derivation_log —— 有产物就要有自己的目录。
    "derivation": "derivation",
    "postprocess": "figures",
    "writing": "paper",
}
#: 架构节点：审稿人写 reviews/；调度器写 notes/（用户看得见的研究记录，
#: 装它写给用户的笔记、结论、快速出的图、编译出的 PDF）。调度器**没有私人
#: 抽屉**：草稿落 run 目录，`.research/orchestration/` 从此只装平台自己的
#: 会话/lane 记账。
SYSTEM_WORKSPACES: dict[str, str] = {
    "reviewer": "reviews",
    "orchestrator": "notes",
}
#: 目录 → 归谁。`_owner_of` 从这里反查，不各写一条 if。
_OWNER_BY_ROOT: dict[str, str] = {
    **{directory: node for node, directory in NODE_WORKSPACES.items()},
    **{directory: node for node, directory in SYSTEM_WORKSPACES.items()},
}


def _node_write_rules() -> str:
    """`access/nodes.yaml` 的节点写权限段 —— 从 NODE_WORKSPACES 派生。

    这一段原先在本文件里手抄了两份（建仓一份、修复一份），加上 NODE_WORKSPACES
    本身，三份名单回答同一个问题："这个项目有哪些节点目录"。

    2026-08-18 接入 observation 时现形：harness 侧的名单改了、这三份没改，于是
    仓库里根本没有 observation/ 目录 —— 而三份名单谁也不会因为对不上而报错。
    """
    return "".join(
        f"  {node}: {{write: [{directory}]}}\n"
        for node, directory in (*NODE_WORKSPACES.items(), *SYSTEM_WORKSPACES.items())
    )


def _nodes_yaml() -> str:
    """整份 `access/nodes.yaml` —— 建仓与 v1→v2 修复共用，不各抄一份。"""
    return (
        "schema_version: 1\ndefault_read: true\ndefault_write: false\n"
        "nodes:\n"
        + _node_write_rules()
        + "  memory_curator: {write: [MEMORY.md]}\n  knowledge: {write: [.research/knowledge]}\n"
        "extensions:\n"
        "  root: runs/extensions\n"
        "  isolation: node_and_run\n"
        "platform:\n"
        "  git_authority: true\n"
        "  write: [" + ", ".join(sorted(PLATFORM_MANAGED_ROOTS)) + "]\n"
    )


PLATFORM_MANAGED_ROOTS = frozenset(
    {
        "project.yaml",
        "PROJECT.md",
        "MEMORY.md",
        "access",
        "resources",
        # 用户交来的原件（core.materials）：平台上传落这里，字节在池里、指针进 git。
        "sources",
        ".research",
        "runs",
    }
)


#: 一次目录列举最多返回多少行。到顶时**必须**在响应里说出来 —— 见 `file_tree`。
_MAX_LISTING_ENTRIES = 1_000


#: 节点工作区的根 —— 值域与 `core.project_workspace._NODE_WORKSPACES` 一致。
#: `_owner_of` 与 `_is_bookkeeping` 都从这里推，不各写一份。
_WORKSPACE_ROOTS = (
    *NODE_WORKSPACES.values(),
    *SYSTEM_WORKSPACES.values(),
    "MEMORY.md",
)


def _workspace_root_of(relative: str) -> str | None:
    """这条路径落在哪个节点的工作区根下（没有就是 None）。"""
    path = PurePosixPath(relative)
    for root in _WORKSPACE_ROOTS:
        candidate = PurePosixPath(root)
        if path == candidate or candidate in path.parents:
            return root
    return None


def _is_bookkeeping(relative: str) -> bool:
    """这条路径是**平台记账**，还是研究产出。

    前端原来自己按"路径里有没有以 `.` 开头的段"判。那条规则对 `.history/`
    `.research/ledger/` 都判对了，只有一个反例 —— 而那个反例恰好是
    用户 2026-09-09 找不到的那篇论文：调度器的工作区是 `.research/orchestration`，
    它**产出的东西**（包括 `latex_build/main.pdf`）于是整片被归进"平台记账"
    折叠起来。目录名带点是它所在位置的事，不是它是什么的事。

    判据改成：先把它所属的**节点工作区根**摘掉，剩下的部分再看有没有点开头
    的段。这样 `.research/orchestration/latex_build/main.pdf` 摘掉根之后是
    `latex_build/main.pdf` —— 研究产出；而 `paper/.drafts/x.md`（若有）
    摘掉 `paper` 之后仍带点开头的段 —— 记账。`.research/contracts/…` 不属于
    任何节点，整条来判 —— 记账。

    放在这里而不是前端，是因为"哪些目录是节点工作区"在这一侧已经有真相源
    （`NODE_WORKSPACES`）。界面自己拿路径形状去猜，就是第二份会分叉的判据。
    """
    root = _workspace_root_of(relative)
    remainder = (
        PurePosixPath(relative).relative_to(root).as_posix() if root else relative
    )
    if remainder in (".", ""):
        return False
    return any(part.startswith(".") for part in PurePosixPath(remainder).parts)


#: 根这一层的顺序 = 研究流程的顺序，从 `NODE_WORKSPACES` 派生。
#:
#: 前端原来自己拿一份 `ROOT_ORDER` 名单排。2026-09-10 真机看出来：那份名单
#: 漏了 `derivation` 和 `observation`（后加的两个节点），于是这两个节点目录
#: 跟 `CODEOWNERS` `PROJECT.md` 混在一起排到了最前面 —— 又是"写名单，新东西
#: 默认漏过"。顺序跟着**节点表**走，加节点自动排对。
_PIPELINE_ORDER = {
    name: index
    for index, name in enumerate(
        (*NODE_WORKSPACES.values(), *SYSTEM_WORKSPACES.values(),
         "sources", "runs", "resources", "access", ".research")
    )
}


def _listing_order(row: dict) -> tuple:
    """同一层里的顺序：先按流程位次，名单外的（散文件、新目录）排在后面。

    **排序不是过滤**：位次表里没有的照样列出来，只是排在节点目录之后。
    """
    name = str(row.get("name") or "")
    return (_PIPELINE_ORDER.get(name, len(_PIPELINE_ORDER)), name)


def _owner_of(relative: str) -> str:
    """这条路径（文件或目录）归谁 —— 目录和文件由**同一个**函数回答。

    以前有两份：建仓写 README 时一份、`file_tree` 里另有一条 if/elif 链。两份
    都在回答"这个东西归谁"，而只有后者认得 `MEMORY.md` 和
    `runs/extensions/<node>/` —— 两份名单迟早分叉，且分叉不报错
    （[[feedback_one_truth_source_per_question]]）。
    """
    parts = PurePosixPath(relative).parts
    if not parts:
        return "platform"
    owner = _OWNER_BY_ROOT.get(parts[0])
    if owner is not None:
        return owner
    if relative == "MEMORY.md":
        return "memory_curator"
    if len(parts) >= 3 and parts[:2] == ("runs", "extensions"):
        return parts[2]
    # `.research/orchestration/` 里只剩平台写的会话/lane 记账 —— 归平台。
    return "platform"


def _the_file_lock():
    """跨进程锁的机制在 harness 侧一处回答（`shared.lib.filelock`）；后端 import
    真的那份，不复制。找不到 harness 就按仓库自己的错误类型说清楚。"""
    try:
        ensure_harness_importable()
        from shared.lib import filelock
    except (HarnessNotImportable, ImportError) as exc:
        raise ProjectRepositoryError(
            "Cross-process Project locking needs the harness checkout "
            "(HARNESS_ROOT) to be importable"
        ) from exc
    return filelock


def _project_md(name: str, description: str | None, lang: str) -> str:
    """新项目的 PROJECT.md 骨架，用建项目那一屏的语言写。"""
    if lang == "en":
        return (f"# {name}\n\n{description or 'A Git-based research project.'}\n\n"
                "## Research objective\n\nDefine the falsifiable objective for this project.\n\n"
                "## Scope and constraints\n\nRecord scientific, ethical, budget, and time constraints.\n\n"
                "## Acceptance criteria\n\nDescribe the evidence required to consider the project complete.\n")
    return (f"# {name}\n\n{description or '一个基于 Git 的科研项目。'}\n\n"
            "## 研究目标\n\n写下这个项目可以被检验的研究目标。\n\n"
            "## 范围与约束\n\n记录科学、伦理、预算和时间方面的约束。\n\n"
            "## 完成标准\n\n说明有了哪些证据，这个项目就算完成。\n")


#: 新项目的 MEMORY.md 骨架。记忆按节读写靠的是 `<!-- section:… -->` 标记（`core.memory`），
#: 不认这些标题，所以标题和说明按建项目那一屏的语言写。
_MEMORY_MD = {
    "en": (
        "# Project memory\n\n"
        "This is the project's single, curated memory. Keep entries concise and linked to "
        "evidence; merge entries that have been superseded instead of starting a second memory.\n\n"
        "## Goals\n\n- Set the project's measurable research goals.\n\n"
        "## Decisions\n\n<!-- YYYY-MM-DD | decision | rationale | evidence/commit -->\n\n"
        "## Findings\n\n<!-- YYYY-MM-DD | finding | confidence | evidence path -->\n\n"
        "## Constraints\n\n<!-- stable constraints that affect research execution -->\n\n"
        "## Open questions\n\n<!-- unresolved questions and the next evidence needed -->\n"
    ),
    "zh": (
        "# 项目记忆\n\n"
        "这是这个项目唯一的记忆，由整理后的条目组成。每条写得简短，并附上证据；"
        "过时的条目合并掉，不要另起一份记忆。\n\n"
        "## 目标\n\n- 确定这个项目可以衡量的研究目标。\n\n"
        "## 决定\n\n<!-- 日期 | 决定 | 理由 | 证据或提交 -->\n\n"
        "## 发现\n\n<!-- 日期 | 发现 | 把握程度 | 证据路径 -->\n\n"
        "## 约束\n\n<!-- 影响研究执行的长期约束 -->\n\n"
        "## 待解决的问题\n\n<!-- 还没解决的问题，以及下一步需要的证据 -->\n"
    ),
}


class ProjectRepositoryError(RuntimeError):
    """A repository invariant or Git operation failed.

    消息是**技术原话**（英文：Git 输出、不变量名）。端点用 `said_of` 说一句两种语言的人话、
    原话进日志；子类里说给人听的那几种（`SaidToAPerson`）照它自己的说。
    """


class ResearchWorkspaceConflictError(ProjectRepositoryError):
    """Preserved research requires an explicit version choice."""


class WorkspaceCatalogueError(SaidToAPerson, ProjectRepositoryError):
    """An existing workspace catalogue cannot be read safely."""

    def __init__(self, path: Path, *, session: str | None = None) -> None:
        if session:
            super().__init__(
                f"无法核实会话 {session} 的迁移快照或旧工作区归属。"
                "请保留原目录，恢复工作区或索引后重试。",
                en="Cannot verify the migration snapshot or previous workspace "
                   f"of session {session}. "
                   "Keep the original files and restore the workspace or index before retrying.",
                evidence=f" ({path})",
            )
            return
        super().__init__(
            "无法读取此项目的工作区索引。请检查文件权限，或从备份恢复索引后重试。",
            en="This project's workspace index could not be read. "
               "Check file permissions or restore the index from a backup and retry.",
            evidence=f" ({path})",
        )


class ProjectFileTooLargeError(SaidToAPerson, ProjectRepositoryError):
    """The file exists but is too big to hand to a browser in one response.

    分出一个子类是因为调用方要能把它和"文件不存在"分开：两者都是
    `ProjectRepositoryError`，但一个该回 404、一个该回 413 并把上限告诉用户。
    合成一种错误的话，界面只能说"打不开"，而用户下一步该做什么完全不同。
    """

    def __init__(self, message: str, *, en: str, size_bytes: int, max_bytes: int) -> None:
        super().__init__(message, en=en)
        self.size_bytes = size_bytes
        self.max_bytes = max_bytes


class ChildLaneConflictError(SaidToAPerson, ProjectRepositoryError):
    """两条 lane 改了同一个文件 —— **不自动解**（RFC D5）。

    六节点目录所有制保证正常情况下零冲突，所以真冲突是"所有制被破坏了"的
    信号，不是一次需要调和的合并。自动解冲突就是「无害的两段能组合出销毁」
    的那个形状：每一步看起来都合理，合起来把一份研究产物改成了谁也没写过的
    样子，而且没人会知道。

    所以这里只做一件事：**吵**，并且指名是哪几个文件。重跑、放弃、还是上报，
    由调度器决定。
    """

    def __init__(self, message: str, *, en: str, lane_id: str, paths: Sequence[str]) -> None:
        super().__init__(message, en=en)
        self.lane_id = lane_id
        self.paths = tuple(paths)


class LaneAlreadyRunning(SaidToAPerson, ProjectRepositoryError):
    """同一个节点已经有一条在跑的 lane —— 第二条合回来必然冲突，开之前就拒。"""


class UndoRefused(SaidToAPerson, ValueError):
    """这次撤销做不了，且说得出为什么（没有可撤销的、动了冻结产物、工作区不干净）。

    `ValueError` 子类：撤销端点原来按 `except ValueError` 接，这一条不改它的接法。
    """


@dataclass(frozen=True, slots=True)
class RepositoryStatus:
    project_id: str
    branch: str
    head_commit: str
    clean: bool
    path: str


@dataclass(frozen=True, slots=True)
class SessionWorkspace:
    project_id: str
    session_id: str
    branch: str
    base_commit: str
    head_commit: str
    path: str
    ahead_by: int
    behind_by: int
    clean: bool
    workspace_id: str = "primary"






@dataclass(frozen=True, slots=True)
class RevisionWrite:
    commit_sha: str
    repository_path: str
    branch: str
    additions: int
    deletions: int


@dataclass(frozen=True, slots=True)
class RepositoryDiff:
    patch: str
    additions: int
    deletions: int
    files_changed: int
    truncated: bool


@dataclass(frozen=True, slots=True)
class ChildLane:
    """一条**子 lane**：派给一个子节点的独立 Git 工作树 + 分支（RFC D4/D5）。

    lane 存在的理由是所有制：一个 Session worktree 只有一条 mutation lane，
    于是"派活之后立刻返回"这件事在 Git 层面做不到 —— 后台 child 会与父节点、
    与平台 checkpoint 并发改同一棵树。给它自己的树，那个冲突就不存在了。
    """

    project_id: str
    session_id: str
    lane_id: str
    node_type: str
    branch: str
    path: str
    #: 开 lane 那一刻 session 分支的 HEAD。merge 与权限判定都从它现算。
    base_commit: str


@dataclass(frozen=True, slots=True)
class LaneMerge:
    """一次 lane 落地的结果。"""

    lane_id: str
    branch: str
    #: None = 这条 lane 一个字都没改（合法：子节点跑了但没产出文件）。
    merge_commit: str | None
    session_head: str
    #: 这次带进 session 分支的路径。
    paths: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CheckpointSelection:
    """一次 checkpoint 校验后的取舍：进库的路径，以及两类**不适合进 Git**的排除。"""

    paths: list[str]
    oversized: tuple[tuple[str, int], ...]
    bulk: tuple[tuple[str, int, int], ...]


@dataclass(frozen=True, slots=True)
class WorkspaceCheckpoint:
    commit_sha: str | None
    branch: str
    paths: tuple[str, ...]
    status: str
    audit_ref: str | None = None
    #: P6：冻结路径守卫的处置记录。(path, action) —— action ∈
    #: "restored"（从 HEAD 恢复了被改动的冻结内容，可验证）|
    #: "refused"（HEAD 内容对不上登记 hash，只把改动挡在 commit 外）
    frozen_violations: tuple[tuple[str, str], ...] = ()
    #: 因为超过 Git blob 上限而**排除出本次 checkpoint** 的文件 (path, bytes)。
    #: 不是违规，是"这个文件不适合进 Git"——见 _validate_checkpoint_paths。
    oversized_excluded: tuple[tuple[str, int], ...] = ()
    #: 因为**整个目录**超过 checkpoint 预算而排除的目录 (dir, bytes, files)。
    #: 数据集的单位是目录 —— 见 _validate_checkpoint_paths。
    bulk_excluded: tuple[tuple[str, int, int], ...] = ()


def _yaml_scalar(value: object) -> str:
    """JSON scalars are valid YAML scalars and avoid an unsafe YAML emitter."""
    return json.dumps(value, ensure_ascii=False)


def _yaml_mapping(values: dict[str, object]) -> str:
    lines = []
    for key, value in values.items():
        if isinstance(value, list):
            if not value:
                lines.append(f"{key}: []")
            else:
                lines.append(f"{key}:")
                lines.extend(f"  - {_yaml_scalar(item)}" for item in value)
        elif value is None:
            lines.append(f"{key}: null")
        else:
            lines.append(f"{key}: {_yaml_scalar(value)}")
    return "\n".join(lines) + "\n"


def _artifact_type_policy_yaml() -> str:
    """Optional semantic publication policy, separate from node handoff.

    Project v2 does not use typed artifacts to move files between nodes.  This
    policy remains for explicit user/API Artifact candidates whose publication
    may require receipts, such as a manuscript release.
    """
    project_types = (
        "survey_report",
        "analysis_report",
        "experiment_log",
        "research_plan",
        "paper_draft",
        "paper_tex",
        "paper_pdf",
        "paper_outline",
        "review_report",
        "code",
        "figure",
        "table",
        "report",
        "data_profile",
        "data_pipeline",
        "dataset",
        "other",
        "manuscript",
        "pre_registration",
        "writing_validation_report",
        "review_critique",
        "clean_results",
        "figure",
        "hypothesis_innovation_report",
        "analysis_research_overview",
        "literature_index",
        "writing_preflight_plan",
    )
    no_receipt = {
        "code",
        "other",
        "report",
        "review_critique",
        "review_report",
        "writing_validation_report",
        "writing_preflight_plan",
    }
    types = {
        artifact_type: {
            "ownership_source": "user_or_legacy_gateway",
            "required_receipts": ([] if artifact_type in no_receipt else ["producer_validation"]),
        }
        for artifact_type in project_types
    }
    types["manuscript"]["required_receipts"] = [
        "writing_validation",
        "review_approval",
    ]
    types["paper_pdf"]["required_receipts"] = [
        "writing_validation",
        "review_approval",
    ]
    for artifact_type in (
        "paper",
        "documentation",
        "benchmark",
        "reference_code",
        "news_article",
        "lab_update",
    ):
        types[artifact_type] = {
            "ownership_source": "user",
            "required_receipts": [],
        }
    return yaml.safe_dump(
        {
            "schema_version": 2,
            "default": "deny",
            "node_ownership_source": "project_directories",
            "types": types,
        },
        allow_unicode=True,
        sort_keys=False,
    )


class GitProjectRepository:
    """All filesystem and Git mutations for one platform Project boundary."""

    _locks_guard = threading.Lock()
    _locks: dict[str, threading.RLock] = {}

    def __init__(self, repository_root: Path | None = None, worktree_root: Path | None = None):
        from app.services.project_locations import ProjectLocations

        self.repository_root = (repository_root or data_root("repositories")).resolve()
        self.worktree_root = (worktree_root or data_root("worktrees")).resolve()
        self.locations = ProjectLocations(self.repository_root)
        self.git = settings.project_git_executable

    @classmethod
    def _lock(cls, project_id: str) -> threading.RLock:
        with cls._locks_guard:
            return cls._locks.setdefault(project_id, threading.RLock())

    @contextmanager
    def _project_lock(self, project_id: str) -> Iterator[None]:
        """Serialize canonical mutations across threads and worker processes.

        跨进程锁的**机制**在 harness 侧一处回答（`shared.lib.filelock`：POSIX
        `flock` / Windows `msvcrt.locking`，两边都真锁）；后端不复制一份。
        """
        project_id = self._safe_id(project_id, "project id")
        lock_directory = self.repository_root / ".locks"
        lock_directory.mkdir(parents=True, exist_ok=True)
        lock_path = lock_directory / f"{project_id}.lock"
        filelock = _the_file_lock()
        with self._lock(project_id), lock_path.open("a+") as handle:
            filelock.acquire(handle)
            try:
                yield
            finally:
                filelock.release(handle)

    @staticmethod
    def _safe_id(value: str, label: str) -> str:
        candidate = str(value).strip()
        if not _SAFE_ID.fullmatch(candidate):
            raise ProjectRepositoryError(f"Unsafe {label}: {value!r}")
        return candidate

    def project_path(self, project_id: str) -> Path:
        # One address boundary for canonical Git and file I/O. Old projects keep
        # their <repository_root>/<id> location; chosen roots are resolved from
        # the installation-local index, including after a backend restart.
        return self.locations.root(self._safe_id(project_id, "project id"))

    def _project_worktrees(self, project_id: str, *, catalogue: dict | None = None) -> Path:
        project_id = self._safe_id(project_id, "project id")
        custom = self.locations.custom_root(project_id)
        if custom:
            return custom / ".research" / "worktrees"
        project = self.project_path(project_id)
        catalogue_path = project / ".git/research/workspaces.json"
        if catalogue is None:
            from app.services.research_workspaces import read_workspace_catalogue

            catalogue = read_workspace_catalogue(catalogue_path)
        if catalogue and catalogue.get("worktree_root"):
            previous = Path(catalogue["worktree_root"])
            if not previous.is_absolute():
                raise WorkspaceCatalogueError(catalogue_path) from ValueError(
                    "Project worktree root must be absolute"
                )
            # Existing project addresses do not change with installation
            # defaults. An explicit project relocation changes their owner
            # root and rebases the physical directory without renaming it.
            if Path(catalogue.get("project_root") or project).resolve() == project.resolve():
                return previous
            return self.worktree_root / previous.name
        return self.worktree_root / _worktree_dir_name(project_id)

    @staticmethod
    def _junction_identity(path: Path) -> dict:
        target = path.resolve(strict=True)
        info = target.stat()
        return {"target": str(target), "directory_id": [info.st_dev, info.st_ino]}

    def owned_worktrees(self, project_id: str, *, catalogue: dict | None = None) -> Path:
        """A catalogue records addresses. Only this installation assigns storage."""
        path = self._project_worktrees(project_id, catalogue=catalogue)
        root = self.project_path(project_id)
        if self.locations.custom_root(project_id):
            allowed = {root / ".research/worktrees"}
        else:
            # Windows also reads the unshortened names of older installations.
            short = hashlib.sha256(project_id.encode()).hexdigest()[:_WORKTREE_DIR_HEX]
            allowed = {self.worktree_root / name for name in (
                project_id, short, _worktree_dir_name(project_id)
            )}
        if path not in allowed:
            raise ProjectRepositoryError("Worktree is outside this project's storage")
        # A pre-provisioned Windows junction can relocate the whole allocation.
        # Return its pinned physical path so descendants still reject redirects.
        marker = root / ".git/research/worktree-junction.json"
        target = path.resolve()
        if target == path and not marker.exists():
            return path
        if (target != path and path.parent == self.worktree_root and path.is_dir()
                and marker.resolve() == marker and marker.is_file()):
            try:
                if json.loads(marker.read_text()) == self._junction_identity(path):
                    return target
            except (OSError, ValueError):
                pass
        raise ProjectRepositoryError("Project worktree storage was redirected or replaced")

    def adopt_project_location(self, project_id: str, recorded_paths: Sequence[str]) -> set[str]:
        """Recognize a legacy project-local root without manufacturing an empty repo.

        Only Git-verified `<project>/.research/worktrees/<session>` locations
        may establish an external binding. A misconfigured global data root
        still fails the existing startup guard.
        """
        project_id = self._safe_id(project_id, "project id")
        roots = set()
        verified = set()
        for recorded in recorded_paths:
            path = Path(recorded).resolve()
            if not path.is_dir() or not (path / ".git").exists():
                continue
            try:
                raw = Path(self._git(path, "rev-parse", "--git-common-dir"))
            except ProjectRepositoryError:
                continue
            common = raw if raw.is_absolute() else (path / raw).resolve()
            canonical = common.parent.resolve()
            metadata_path = canonical / "project.yaml"
            metadata = yaml.safe_load(metadata_path.read_text()) if metadata_path.is_file() else {}
            if not isinstance(metadata, dict) or metadata.get("project_id") != project_id:
                raise ProjectRepositoryError("Workspace identity does not match this project")
            bound = self.project_path(project_id).resolve()
            project_local = path.parent == canonical / ".research/worktrees"
            if not project_local and canonical != bound:
                continue
            roots.add(canonical)
            verified.add(str(path))
        if len(roots) > 1:
            raise ProjectRepositoryError("Recorded sessions refer to different project repositories; preserve and review both roots")
        if roots:
            root = roots.pop()
            configured = self.project_path(project_id)
            if root != configured.resolve():
                if (configured / ".git").exists():
                    raise ProjectRepositoryError("Existing project root and preserved research root diverge; neither was overwritten")
                with self._project_lock(project_id):
                    self.locations.register(project_id, root)
        return verified


    def session_path(self, project_id: str, session_id: str) -> Path:
        """Resolve a conversation's workspace; creating a chat never forks files."""
        project_id = self._safe_id(project_id, "project id")
        session_id = self._safe_id(session_id, "session id")
        if not (self.project_path(project_id) / ".git").exists():
            legacy = self.worktree_root / project_id / session_id
            return legacy if legacy.is_dir() else self.project_path(project_id)
        return Path(self.workspace_catalogue(project_id).workspace(session_id)["path"])


    def workspace_catalogue(self, project_id: str):
        from app.services.research_workspaces import WorkspaceCatalogue
        return WorkspaceCatalogue(self, project_id)


    def session_runtime_path(self, project_id: str, session_id: str) -> Path:
        if not (self.project_path(project_id) / ".git").exists():
            from app.services.research_workspaces import WorkspaceCatalogue
            legacy = self.worktree_root / self._safe_id(project_id, "project id") / self._safe_id(session_id, "session id")
            if legacy.is_dir():
                return WorkspaceCatalogue._legacy_runtime(legacy)
            return self._project_worktrees(project_id) / "runtime" / _worktree_dir_name(session_id) / "runs"
        return self.workspace_catalogue(project_id).runtime_path(
            self._safe_id(session_id, "session id")
        )


    def _require_conversation_workspace(self, project_id: str, session_id: str) -> None:
        catalogue = self.workspace_catalogue(project_id)
        data = catalogue.read()
        if session_id in data.get("sessions", {}):
            return
        if not data and catalogue.workspace(session_id)["id"].startswith("legacy-"):
            return
        raise ProjectRepositoryError("Session is not attached to a research workspace")


    def session_branch(self, project_id: str, session_id: str) -> str:
        return str(self.workspace_catalogue(project_id).workspace(session_id)["branch"])


    # ── 子 lane（RFC 异步运行时 D4 / D5）────────────────────────────────────
    #
    # ## 为什么 lane 原语长在这里，而不是"调度器侧机械 merge"
    #
    # RFC 的 D5 写的是「子分支跑完 → **调度器侧**机械 merge 回 session 分支」。
    # 核对代码之后那句不成立：**worker 全程不碰 git**。节点写完文件只发一条
    # `workspace_checkpoint_requested`（core/project_workspace.py），真正 commit
    # 的是 App Server —— Git 写权限从设计上就只在平台这一侧
    # （`checkpoint_session_workspace` 的 docstring 原话："The node reports paths
    # but never receives Git authority."）。
    #
    # 所以 lane 的三个动作（开 / 落 / 合）都必须是**平台**的动作，由调度器
    # 经协议请求。这不是实现选择，是既有的权限边界，改它等于让节点能改历史。
    #
    # ## lane 的注册表就是 Git 自己
    #
    # 不另存一份"当前有哪些 lane"。`git worktree list` + 分支名就是答案，
    # 而它与磁盘上的事实**不可能**分叉（那正是另存一份必然带来的东西）。

    #: lane 分支/工作树的命名。两处都从这里取。
    #:
    #: ⚠️ **不能**叫 `session/<sid>/lane/<lid>` —— Git 的 ref 名是目录：
    #: `refs/heads/session/s1` 存在时就不可能再有 `refs/heads/session/s1/lane/l1`
    #: （`cannot lock ref … 'refs/heads/session/s1' exists`）。第一版就是这么
    #: 写的，十六条测试一起红。这类事只有真 git 说了算，替身测不出来。
    def lane_branch(self, session_id: str, lane_id: str) -> str:
        return (
            f"lane/{self._safe_id(session_id, 'session id')}"
            f"/{self._safe_id(lane_id, 'lane id')}"
        )

    def lane_path(self, project_id: str, session_id: str, lane_id: str) -> Path:
        """lane 工作树的位置 —— **session 工作树之外**。

        放进 session 树里面，Git 会把整棵 lane 当成 session 的未跟踪垃圾，
        而 checkpoint 的脏路径枚举是 `--untracked-files=all`。
        """
        return (
            self.owned_worktrees(project_id)
            / f"{_worktree_dir_name(self._safe_id(session_id, 'session id'))}__lane__"
              f"{_worktree_dir_name(self._safe_id(lane_id, 'lane id'))}"
        )

    def open_child_lanes(self, project_id: str, session_id: str, *, shared_workspace: bool = False) -> tuple[ChildLane, ...]:
        """这个 session 此刻开着哪些 lane —— **从 Git 现算**。"""
        repo = self.project_path(project_id)
        prefix = f"lane/{self._safe_id(session_id, 'session id')}/"
        raw = self._git(repo, "worktree", "list", "--porcelain", check=False)
        lanes: list[ChildLane] = []
        path = ""
        for line in raw.splitlines():
            if line.startswith("worktree "):
                path = line[len("worktree "):].strip()
            elif line.startswith("branch "):
                ref = line[len("branch "):].strip()
                branch = ref.removeprefix("refs/heads/")
                lane_parts = branch.split("/")
                same_workspace = (shared_workspace and len(lane_parts) == 3 and lane_parts[0] == "lane"
                    and self.session_path(project_id, lane_parts[1]) == self.session_path(project_id, session_id))
                if not branch.startswith(prefix) and not same_workspace:
                    continue
                lane_session, lane_id = lane_parts[1:]
                lanes.append(
                    ChildLane(
                        project_id=project_id,
                        session_id=lane_session,
                        lane_id=lane_id,
                        node_type=self._lane_node_type(Path(path), branch),
                        branch=branch,
                        path=path,
                        base_commit=self._git(
                            repo, "merge-base", self.session_branch(project_id, session_id), branch,
                            check=False,
                        ),
                    )
                )
        return tuple(lanes)


    def _lane_node_type(self, path: Path, branch: str) -> str:
        """lane 是给哪个节点开的 —— 记在**开 lane 那条提交**的 trailer 里。

        不另存一个 registry 文件：那会是第二个真相源，而它一定会和 Git 分叉
        （worktree 被手工删掉、分支被改名…）。trailer 与分支同生共死。
        """
        raw = self._git(path, "log", "-1", "--format=%B", branch, check=False)
        for line in raw.splitlines():
            if line.startswith("Lane-Node-Type:"):
                node = line.split(":", 1)[1].strip()
                return NODE_TYPE_ALIASES.get(node, node)
        return ""

    def open_child_lane(
        self,
        *,
        project_id: str,
        session_id: str,
        lane_id: str,
        node_type: str,
    ) -> ChildLane:
        """给一个子节点开一条 lane。已经开着同一条（同 id 同节点）→ 原样返回。

        ## 同节点并行机械禁令（RFC D5）

        同一个 node_type 已经有 lane 开着就拒绝：两条 lane 会改同一个节点目录，
        合第二条**必然**冲突。这件事判据能机械回答，就不交给模型 —— 让它在
        派发那一刻就撞墙，比让它跑完一小时再在 merge 处炸掉便宜得多。
        """
        project_id = self._safe_id(project_id, "project id")
        session_id = self._safe_id(session_id, "session id")
        lane_id = self._safe_id(lane_id, "lane id")
        node = re.sub(r"[^A-Za-z0-9._-]+", "-", str(node_type)).strip("-.")[:64]
        node = NODE_TYPE_ALIASES.get(node, node)
        if not node:
            raise ProjectRepositoryError("Child lane needs a node type")
        repo = self.project_path(project_id)
        branch = self.lane_branch(session_id, lane_id)
        path = self.lane_path(project_id, session_id, lane_id)
        with self._project_lock(project_id):
            session = self.session_status(project_id, session_id)
            for existing in self.open_child_lanes(project_id, session_id, shared_workspace=True):
                if existing.lane_id == lane_id:
                    if existing.node_type != node:
                        raise ProjectRepositoryError(
                            f"Lane {lane_id} already belongs to node "
                            f"{existing.node_type!r}, not {node!r}"
                        )
                    return existing
                if existing.node_type == node:
                    raise LaneAlreadyRunning(
                        f"{node} 已经有一条在跑的 lane（{existing.lane_id}）——"
                        "同一个节点不能并行两条：两条都会改同一个节点目录，"
                        "合第二条必然冲突。等它落地，或者先放弃它。",
                        en=f"{node} already has a running lane ({existing.lane_id}) — one node cannot "
                           "run two in parallel: both would change the same node directory, so merging "
                           "the second is bound to conflict. Wait for it to land, or abandon it first.",
                    )
            base = session.head_commit
            path.parent.mkdir(parents=True, exist_ok=True)
            self._git(repo, "worktree", "add", "-b", branch, str(path), base)
            self._configure_identity(path)
            self.workspace_catalogue(project_id).descriptor({"id": session.workspace_id, "path": str(path), "branch": branch})
            # 开 lane 本身留一条提交：它带着 `Lane-Node-Type` trailer，于是
            # "这条 lane 是给谁开的"与分支同生共死，不需要第二份记录。
            self._write(
                path,
                f".research/orchestration/lanes/{lane_id}.yaml",
                _yaml_mapping(
                    {
                        "schema_version": 1,
                        "lane_id": lane_id,
                        "session_id": session_id,
                        "node_type": node,
                        "base_commit": base,
                    }
                ),
            )
            self._git(path, "add", f".research/orchestration/lanes/{lane_id}.yaml")
            self._git(
                path, "commit", "-m", f"lane: open {lane_id} for {node}",
                "-m", f"Lane-Node-Type: {node}\nSession-ID: {session_id}\n"
                      f"Base-Commit: {base}",
            )
            return ChildLane(
                project_id=project_id,
                session_id=session_id,
                lane_id=lane_id,
                node_type=node,
                branch=branch,
                path=str(path),
                base_commit=base,
            )

    #: 只有一个写者的共享文件：它们不属于任何节点目录，所以所有制保证不了
    #: 零冲突。lane 不许带着它们落地 —— 改动要走 proposal，由调度器单写
    #: （与 KB「无直接写路径」同构，RFC D5）。
    SHARED_SINGLE_WRITER_PATHS: tuple[str, ...] = ("MEMORY.md",)

    def merge_child_lane(
        self, *, project_id: str, session_id: str, lane_id: str
    ) -> LaneMerge:
        """把一条 lane 落回 session 分支。冲突**不解**，抛 `ChildLaneConflictError`。"""
        project_id = self._safe_id(project_id, "project id")
        session_id = self._safe_id(session_id, "session id")
        lane_id = self._safe_id(lane_id, "lane id")
        repo = self.project_path(project_id)
        branch = self.lane_branch(session_id, lane_id)
        lane_root = self.lane_path(project_id, session_id, lane_id)
        with self._project_lock(project_id):
            if not lane_root.is_dir():
                raise ProjectRepositoryError(f"Child lane is not open: {lane_id}")
            session = self.session_status(project_id, session_id)
            root = Path(session.path)
            # 没 checkpoint 就来 merge = 子节点的活还在工作区里没进 Git。
            # 这里**不替它 commit**：谁写的谁负责入库，代提交等于把"这段产物
            # 属于哪个 run"这件事变成猜的。
            if self._git(lane_root, "status", "--porcelain=v1"):
                raise ProjectRepositoryError(
                    f"Lane {lane_id} has uncommitted work — checkpoint it before merging"
                )
            merge_base = self._git(repo, "merge-base", session.branch, branch)
            lane_head = self._git(lane_root, "rev-parse", "HEAD")
            changed = tuple(
                line for line in self._git(
                    repo, "diff", "--name-only", f"{merge_base}..{lane_head}"
                ).splitlines() if line.strip()
            )
            # 开 lane 那条自己的登记文件不算产出。
            changed = tuple(
                path for path in changed
                if path != f".research/orchestration/lanes/{lane_id}.yaml"
            )
            if not changed:
                return LaneMerge(
                    lane_id=lane_id, branch=branch, merge_commit=None,
                    session_head=session.head_commit, paths=(),
                )
            shared = tuple(p for p in changed if p in self.SHARED_SINGLE_WRITER_PATHS)
            if shared:
                raise ChildLaneConflictError(
                    f"Lane {lane_id} changed shared single-writer file(s): "
                    + ", ".join(shared)
                    + " —— 这些文件不属于任何节点目录，所有制保证不了零冲突。"
                    "改动要随完成回报交 proposal，由调度器单写落盘。",
                    en=f"Lane {lane_id} changed shared single-writer file(s): "
                       + ", ".join(shared)
                       + " — these files belong to no node directory, so ownership cannot guarantee "
                       "zero conflicts. Changes have to come back as a proposal with the completion "
                       "report, and the scheduler writes them alone.",
                    lane_id=lane_id, paths=shared,
                )
            if self._git(root, "status", "--porcelain=v1"):
                raise ProjectRepositoryError(
                    "Session worktree is dirty — merge needs a clean lane to land on"
                )
            # ⚠️ merge commit **必须带 `Session-ID` trailer**（RFC D6）。
            #
            # `_commits_not_made_by_platform` 认的是"平台身份 + 这个 session 的
            # trailer"两条一起。少了 trailer，平台自己做的 merge 会被自己的权威
            # 判据当成外人 → 下一次 checkpoint fail-closed → **会话再也自己好
            # 不了**。这个症状是老朋友（2026-08-13 E2E v26，一条 run 在 8.9 小时
            # 模拟跑完之前就死了），D6 就是为它写的。
            #
            # 同理：lane 里的**每一条**提交都要带它，否则 merge 会把一段没有
            # trailer 的历史接进 session 分支，从此这条会话的权威链永久带毒。
            # 节点侧那条由 `checkpoint_session_workspace` 保证（它一直在写）。
            rc, _ = self._git_exit_code(
                root, "merge", "--no-ff", "--no-edit",
                "-m", f"lane: merge {lane_id} ({branch})\n\n"
                      f"Lane-ID: {lane_id}\nSession-ID: {session_id}",
                branch,
            )
            if rc != 0:
                conflicted = tuple(
                    line for line in self._git(
                        root, "diff", "--name-only", "--diff-filter=U", check=False
                    ).splitlines() if line.strip()
                )
                self._git(root, "merge", "--abort", check=False)
                raise ChildLaneConflictError(
                    f"Lane {lane_id} conflicts with the Session branch on: "
                    + ", ".join(conflicted or ("<unknown>",))
                    + " —— 六节点目录所有制保证正常情况下零冲突，所以这是"
                    "所有制被破坏了的信号。不自动解：重跑、放弃还是上报，由调度器定。",
                    en=f"Lane {lane_id} conflicts with the Session branch on: "
                       + ", ".join(conflicted or ("<unknown>",))
                       + " — node-directory ownership guarantees zero conflicts in normal operation, "
                       "so this signals that ownership was broken. Not resolved automatically: the "
                       "scheduler decides whether to rerun, abandon or escalate.",
                    lane_id=lane_id, paths=conflicted,
                )
            return LaneMerge(
                lane_id=lane_id, branch=branch,
                merge_commit=self._git(root, "rev-parse", "HEAD"),
                session_head=self._git(root, "rev-parse", "HEAD"),
                paths=changed,
            )

    def close_child_lane(
        self, *, project_id: str, session_id: str, lane_id: str, delete_branch: bool = True
    ) -> None:
        """撤掉一条 lane 的工作树（默认连分支一起删）。

        `delete_branch=False` 用于**放弃**：树撤掉、分支留着，那段工作还能被
        人翻出来。「只留证据不判决」—— 放弃一条 lane 不该顺手销毁它的历史。
        """
        project_id = self._safe_id(project_id, "project id")
        session_id = self._safe_id(session_id, "session id")
        lane_id = self._safe_id(lane_id, "lane id")
        repo = self.project_path(project_id)
        path = self.lane_path(project_id, session_id, lane_id)
        branch = self.lane_branch(session_id, lane_id)
        with self._project_lock(project_id):
            if path.exists():
                self._git(repo, "worktree", "remove", "--force", str(path), check=False)
            self._git(repo, "worktree", "prune", check=False)
            if delete_branch:
                self._git(repo, "branch", "-D", branch, check=False)

    def _git(
        self,
        cwd: Path,
        *args: str,
        check: bool = True,
        env: dict[str, str] | None = None,
    ) -> str:
        _refuse_the_event_loop_thread(args[0] if args else "git")
        try:
            result = _run_git([self.git, *args], cwd=cwd, env=env, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            operation = args[0] if args else "git"
            raise ProjectRepositoryError(f"Git operation failed: {operation}") from exc
        if check and result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()[-1500:]
            raise ProjectRepositoryError(
                f"git {' '.join(args)} failed ({result.returncode}): {detail}"
            )
        # NUL-delimited Git output carries literal filenames, including whitespace.
        return result.stdout if "-z" in args else result.stdout.strip()

    #: 未跟踪的瞬时文件后缀 —— 内容无关，不该 wedge 整条 stage→publish 交付链。
    #: 2026-08-23 实测（E2E v30）：一个残留 `MEMORY.md.lock` 让 stage_artifact_candidate
    #: 与 receipt 写入全部 503 "Session worktree has uncommitted changes"，referee 已批
    #: 的 manuscript/prereg/results 一个都发不出去，Artifacts 面永远空。锁文件是写者
    #: 崩溃/被打断留下的墓碑，绝不是待发布内容。
    _TRANSIENT_UNTRACKED_SUFFIXES = (".lock",)

    def _worktree_has_blocking_changes(self, root: Path) -> bool:
        """worktree 是否有**该拦住写入**的未提交改动。

        跟踪文件的任何改动（modified/added/deleted/renamed）一律拦 —— 那是真的
        完整性风险。**只**放行未跟踪且命中 `_TRANSIENT_UNTRACKED_SUFFIXES` 的文件
        （扫盘式判断：命中后缀才放，其余一律拦，不写“允许名单”反向漏）。
        """
        status = self._git(root, "status", "--porcelain")
        if not status:
            return False
        for line in status.splitlines():
            if not line.strip():
                continue
            code = line[:2]
            path = line[3:].strip().strip('"')
            if code == "??" and path.endswith(self._TRANSIENT_UNTRACKED_SUFFIXES):
                continue
            return True
        return False

    @staticmethod
    def _write(root: Path, relative: str, content: str) -> None:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def _configure_identity(self, path: Path) -> None:
        self._git(path, "config", "user.name", "Research Platform")
        self._git(path, "config", "user.email", "research-platform@localhost")
        self._git(path, "config", "commit.gpgsign", "false")

    def write_research_template(self, temporary: Path, *, project_id: str, name: str,
                                description: str | None, research_domain: str | None,
                                lang: str, owner_id: str) -> None:
        """Only platform-owned scaffolding. Never copy a live project's research."""
        self._write(
            temporary,
            "project.yaml",
            _yaml_mapping(
                {
                    "schema_version": PROJECT_SCHEMA_VERSION,
                    "project_id": project_id,
                    "title": name,
                    "description": description,
                    "research_domain": research_domain,
                    "status": "active",
                    "default_branch": DEFAULT_BRANCH,
                    "publication_mode": "interactive",
                }
            ),
        )
        self._write(temporary, "PROJECT.md", _project_md(name, description, lang))
        self._write(temporary, "MEMORY.md", _MEMORY_MD.get(lang) or _MEMORY_MD["zh"])
        self._write(
            temporary,
            "CODEOWNERS",
            "* @project-leads\n/access/ @project-admins\n",
        )
        self._write(
            temporary,
            ".gitattributes",
            "*.pdf diff=pdf\n*.png diff=image\n*.jpg diff=image\n"
            "*.json text eol=lf\n*.yaml text eol=lf\n",
        )
        self._write(
            temporary,
            ".gitignore",
            # `.research/runtime/` 不进版本，但**不是缓存**：一次研究
            # 到底发生了什么（transcript / events / checkpoint / 工具
            # 原文）全部在那下面，没有任何一步能把它重算回来。
            ".research/runtime/\n.research/locks/\n.research/worktrees/\n"
            "**/__pycache__/\n**/.pytest_cache/\n**/.venv/\n"
            "**/build/\n**/cache/\n"
            "*.tmp\n*.swp\n.DS_Store\n",
        )
        self._write(
            temporary,
            "access/members.yaml",
            "schema_version: 1\nmembers:\n"
            f'  - user_id: {_yaml_scalar(owner_id)}\n    role: "lead"\n',
        )
        self._write(
            temporary,
            "access/roles.yaml",
            "schema_version: 1\n"
            "roles:\n"
            "  lead: [read, propose, review, merge, administer]\n"
            "  researcher: [read, propose]\n"
            "  reviewer: [read, review]\n"
            "  viewer: [read]\n",
        )
        self._write(
            temporary,
            "access/artifact-types.yaml",
            _artifact_type_policy_yaml(),
        )
        self._write(temporary, "access/nodes.yaml", _nodes_yaml())
        for directory in (
            *NODE_WORKSPACES.values(),
            *SYSTEM_WORKSPACES.values(),
            "runs",
            ".research/orchestration/sessions",
            ".research/releases",
        ):
            # 目录靠 `.gitkeep` 占位，**不**再写一份 README 所有权样板。
            #
            # 那段样板（"Owner: `x`. The owner controls…"）是这个仓库里
            # 第三份"哪些目录归谁"的名单 —— 前两份是 `NODE_WORKSPACES`
            # 和 `access/nodes.yaml`，而只有后者是真的被执行的那一份
            # （checkpoint 读它判越界）。三份回答同一个问题，改一处不会
            # 让另外两处报错。
            #
            # 而且它本来就没人看：orientation hook 里的
            # `_BOILERPLATE_README` 专门把这一句滤掉 —— E2E v13 的结论是
            # "每个节点都挂着一句 Owner: `x`.，零信息量，还掩盖了'这个
            # 节点还没写自述'"。框架一边生成它、一边过滤它。
            #
            # 节点想写自述照样可以写 `README.md`，那时它才**是**自述。
            self._write(temporary, f"{directory}/.gitkeep", "")
        self._write(temporary, ".research/schema-version", f"{PROJECT_SCHEMA_VERSION}\n")
        self._write(
            temporary,
            ".research/repository.yaml",
            "schema_version: 2\nauthority: platform_git\n"
            "session_isolation: worktree\ncheckpoint: every_run_outcome\n"
            "interactive_publish: manual\ncontinuous_publish: automatic\n"
            "artifact_transport: disabled\n",
        )

    def initialize_project(
        self,
        *,
        project_id: str,
        name: str,
        description: str | None,
        research_domain: str | None,
        owner_id: str,
        lang: str = "zh",
        root_folder: str | None = None,
        recorded_paths: Sequence[str] = (),
    ) -> RepositoryStatus:
        """Create the fixed Project schema and its genesis commit, idempotently.

        `lang` 是建项目那一屏的语言：PROJECT.md / MEMORY.md 的骨架用它写 —— 打开新项目
        第一眼看到的就是这两份文件。没说（补建旧项目的仓库）就按界面的默认语言。
        """
        project_id = self._safe_id(project_id, "project id")
        if recorded_paths:
            self.adopt_project_location(project_id, recorded_paths)
            if not (self.project_path(project_id) / ".git").exists():
                raise ProjectRepositoryError("Previous research is unreachable; restore its recorded location before continuing")
        with self._project_lock(project_id):
            destination = self.locations.prepare(project_id, root_folder)
            if destination.resolve() != destination:
                raise ProjectRepositoryError("Project destination has been redirected")
            if (destination / ".git").is_dir():
                self._require_current_schema(destination, project_id=project_id)
                return self.status(project_id)
            if destination.exists() and any(destination.iterdir()):
                raise ProjectRepositoryError(
                    f"Project repository path is non-empty but is not Git: {destination}"
                )
            destination.parent.mkdir(parents=True, exist_ok=True)
            # 不用 tempfile.mkdtemp：它按 0o700 建，Windows 上是只认 owner 的受保护 DACL，改名成正式
            # 仓库之后照样留着 —— 提权跑过一次的项目，之后正常运行就打不开（#1263 诊断包）。
            ensure_harness_importable()
            from shared.lib.private_files import mkdir_private

            # Stage beside the destination: a chosen root may live on another volume.
            temporary = destination.parent / f".{project_id}.init-{secrets.token_hex(6)}"
            mkdir_private(temporary, exist_ok=False)
            try:
                self._git(temporary, "init", "-b", DEFAULT_BRANCH)
                self._configure_identity(temporary)
                self.write_research_template(temporary, project_id=project_id, name=name,
                    description=description, research_domain=research_domain, lang=lang, owner_id=owner_id)
                self._git(temporary, "add", "--all")
                self._git(
                    temporary,
                    "commit",
                    "-m",
                    "project: initialize research repository",
                    "-m",
                    f"Project-ID: {project_id}\nSchema-Version: {PROJECT_SCHEMA_VERSION}",
                )
                # Only this exact, freshly initialized tree may host the first automatic study.
                self._write(temporary, ".git/research/template-head", self._git(temporary, "rev-parse", "HEAD"))
                # Persist the address before installing the tree, so an index write
                # failure cannot leave an unregistered repository in the chosen folder.
                allocation = self.worktree_root / _worktree_dir_name(project_id)
                if destination == self.repository_root / project_id and allocation.resolve() != allocation:
                    if (allocation.parent.resolve() != self.worktree_root
                            or not allocation.is_dir() or any(allocation.iterdir())):
                        raise ProjectRepositoryError("Expected an empty project worktree junction")
                    self._write(temporary, ".git/research/worktree-junction.json",
                                json.dumps(self._junction_identity(allocation)))
                self.locations.register(project_id, destination, temporary)
                try:
                    if destination.exists():
                        destination.rmdir()
                    temporary.replace(destination)
                except Exception:
                    self.locations.unregister(project_id)
                    raise
                temporary = destination
                return self.status(project_id)
            except Exception:
                if temporary.exists() and temporary != destination:
                    shutil.rmtree(temporary, ignore_errors=True)
                raise

    def _require_current_schema(self, root: Path, *, project_id: str) -> None:
        """这个目录里已经有仓库：它必须就是现行版式，否则报错，不悄悄改写。

        这里曾经有一台 v1→v2 迁移器（把 `PROJECT.yaml`/`memory/`/`artifacts/`
        搬进 `.research/legacy/v1/`、重写 `MEMORY.md`、再提交一个迁移 commit）。
        v1 版式只在 2026-08-06 之前的内部开发数据里出现过，没有任何发出去的
        版本写过它，所以迁移器连同它的服务对象一起拆了。
        """
        marker = root / ".research/schema-version"
        try:
            current = int(marker.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            current = 0
        metadata = root / "project.yaml"
        if (current == PROJECT_SCHEMA_VERSION and metadata.is_file() and not metadata.is_symlink()
                and (root / ".git").is_dir() and (root / ".git").resolve() == root / ".git"
                and marker.resolve() == marker and root.resolve() == root):
            try:
                record = yaml.safe_load(metadata.read_text(encoding="utf-8"))
            except (OSError, ValueError, yaml.YAMLError) as exc:
                raise ProjectRepositoryError("Project identity cannot be verified") from exc
            if isinstance(record, dict) and str(record.get("project_id")) == project_id:
                return
            raise ProjectRepositoryError("Project directory identity does not match this project")
        raise ProjectRepositoryError(
            f"Project repository {project_id} is not schema v{PROJECT_SCHEMA_VERSION} "
            f"(found v{current or 'unknown'} at {root}); it will not be rewritten in place"
        )

    def status(self, project_id: str) -> RepositoryStatus:
        path = self.project_path(project_id)
        if not (path / ".git").is_dir():
            raise ProjectRepositoryError(f"Project repository is not initialized: {project_id}")
        branch = self._git(path, "branch", "--show-current") or DEFAULT_BRANCH
        return RepositoryStatus(
            project_id=project_id,
            branch=branch,
            head_commit=self._git(path, "rev-parse", "HEAD"),
            clean=not bool(self._git(path, "status", "--porcelain")),
            path=str(path),
        )

    def policy_hash(self, project_id: str, revision: str = "HEAD") -> str:
        """Hash the exact governance inputs used to derive workflow status."""
        repo = self.project_path(project_id)
        digest = hashlib.sha256()
        for relative in (
            "project.yaml",
            "access/nodes.yaml",
            "access/roles.yaml",
            "access/members.yaml",
            "access/artifact-types.yaml",
        ):
            content = self._git(repo, "show", f"{revision}:{relative}")
            digest.update(relative.encode())
            digest.update(b"\0")
            digest.update(content.encode())
            digest.update(b"\0")
        return digest.hexdigest()

    def read_file_at_revision(
        self, project_id: str, relative_path: str, revision: str = "HEAD"
    ) -> str:
        """Read one tracked file without exposing the Git command boundary."""
        safe_path = self._safe_relative_path(relative_path)
        return self._git(self.project_path(project_id), "show", f"{revision}:{safe_path}")

    def _listing_root(self, project_id: str, session_id: str | None) -> Path:
        if not session_id:
            return self.project_path(project_id)
        self._require_conversation_workspace(project_id, session_id)
        root = self.session_path(project_id, session_id)
        if not root.is_dir():
            raise ProjectRepositoryError(f"Research workspace is unavailable: {root}")
        return root

    def material_inventory(self, project_id: str, *, session_id: str | None = None) -> dict:
        """The composer only needs material receipts, including names of missing files."""
        catalogue = self.workspace_catalogue(project_id) if session_id and (
            self.project_path(project_id) / ".git").exists() else None
        data = catalogue.read() if catalogue else {}
        pending = data.get("automatic", {}).get(session_id, {}).get("uploads", {})
        root = None if catalogue and catalogue.pending(data, session_id) else self._listing_root(project_id, session_id)
        materials = _materials_if_available()
        references = materials.inventory(root) if materials is not None and root else ()
        rows = [
            {"path": ref.path, "name": ref.name, "sizeBytes": ref.size_bytes,
             "sha256": ref.sha256, "missing": not ref.present}
            for ref in references
        ]
        for key, ref in pending.items():
            name = ref.get("name", key)  # Legacy entries were keyed by filename.
            rows.append({"path": f"sources/{name}", "name": name, "sha256": ref["sha256"],
                         "missing": False, "staged": True, "uploadId": ref["id"],
                         "uploadedBy": ref["uploaded_by"], "sizeBytes": ref.get("size_bytes")})
        return {"entries": sorted(rows, key=_listing_order)}

    def file_tree(
        self,
        project_id: str,
        *,
        session_id: str | None = None,
        path: str = "",
        max_entries: int = _MAX_LISTING_ENTRIES,
        expanded: Sequence[str] = (),
    ) -> dict[str, object]:
        """列举 `path` 这一层的直接子项 —— 目录在前，文件在后。

        ## 为什么是一层，不是"整棵树一次给完"

        原来这里把整个工作区排成一个平坦列表，按路径字母序切前 5000 条。
        2026-09-09 在一个真项目上现形：9171 个文件，`.research/`(4542) 和
        `observation/`(4520) 按字母序排在前面就把配额吃光，于是 `figures/`
        `project.yaml` `resources/` `reviews/` `runs/` `paper/` —— **字母序
        排在 o 后面的每一个顶层目录整个消失**，包括用户当时正在找的那篇论文。

        真正致命的不是切，是**切得没有声音**：响应里没有任何字段说"还有 4171
        个文件没给你"，于是界面理直气壮地显示"5000 Project files"，用户和
        agent 都只能猜是不是界面折叠了。[[feedback_absent_check_looks_like_passed_check]]

        一层一层给之后，"字母序靠后的整个目录凭空消失"这件事在构造上不可能
        发生：每一层的目录行都在，展开才要钱。单层仍然可能到顶（一个目录直接
        塞了几千个文件），那时 `truncated` / `totalEntries` 会**说出来**。

        返回值里的 `totalFiles` 是整个工作区的文件总数 —— 界面要能回答"这个
        项目一共有多少文件"，那个问题不该靠把它们全列一遍来回答。
        """
        if session_id and (self.project_path(project_id) / ".git").exists():
            catalogue = self.workspace_catalogue(project_id)
            if catalogue.pending(catalogue.read(), session_id):
                return {"path": "", "entries": [], "totalEntries": 0, "truncated": False, "totalFiles": 0}
        root = self._listing_root(project_id, session_id)
        prefix = self._safe_relative_path(path) if str(path).strip() else ""
        levels = dict.fromkeys([prefix, *(self._safe_relative_path(item) for item in expanded)])
        materials = _materials_if_available()
        tracked = {
            self._safe_relative_path(item)
            for item in self._git(root, "ls-files", "-z").split("\0")
            if item
        }
        untracked = {
            self._safe_relative_path(item)
            for item in self._git(root, "ls-files", "--others", "--exclude-standard", "-z").split(
                "\0"
            )
            if item
        }
        changed = {
            self._safe_relative_path(item)
            for item in self._git(root, "diff", "--name-only", "HEAD").splitlines()
            if item.strip()
        }

        def status_of(relative: str) -> str:
            if relative in untracked:
                return "untracked"
            return "modified" if relative in changed else "committed"

        # 材料（用户交来的文件）的字节是 gitignored 的，Git 只看得见 `.ref`
        # 指针。把指针端出去等于让用户在自己的文件树里找不到自己传的文件，
        # 只看见一个 `.ref` 双胞胎 —— 所以指针那一行换成材料本身那一行，
        # 真名、真大小、真状态（状态问的是**指针**进没进 main：字节从不进
        # 版本，拿它回答"这份材料跨会话可见了吗"只会答错）。
        material_rows: dict[str, dict[str, object]] = {}
        if materials is not None:
            for reference in materials.inventory(root):
                material_rows[reference.path] = {
                    "path": reference.path,
                    "name": PurePosixPath(reference.path).name,
                    "kind": "file",
                    "sizeBytes": reference.size_bytes,
                    "owner": "platform",
                    "bookkeeping": False,
                    "tracked": reference.ref_path in tracked,
                    "status": status_of(reference.ref_path),
                    "source": reference.source,
                    "uploadedBy": reference.uploaded_by,
                    "uploadedAt": reference.uploaded_at,
                    "note": reference.note,
                    "sha256": reference.sha256,
                    "missing": not reference.present,
                }

        materials_prefix = (
            f"{materials.MATERIALS_RELATIVE}/" if materials is not None else None
        )
        every_file: dict[str, int] = {}
        for relative in tracked | untracked:
            if materials_prefix is not None and relative.startswith(materials_prefix):
                continue
            candidate = root / relative
            try:
                every_file[relative] = candidate.stat().st_size
            except OSError:
                # ls-files 报了它、盘上没有（刚被删、或是嵌套仓库的目录项）。
                # 少一行比整棵树抛错好。
                continue
        for relative, row in material_rows.items():
            every_file[relative] = int(row["sizeBytes"])

        # A refresh covers only the requested levels. Share one snapshot within this
        # request, never across permission checks, uploads or workspace switches.
        by_level: dict[str, tuple[list[dict], dict[str, dict]]] = {
            level: ([], {}) for level in levels
        }
        for relative, size in every_file.items():
            parts = PurePosixPath(relative).parts
            for depth in range(len(parts)):
                parent = "/".join(parts[:depth])
                if parent not in by_level:
                    continue
                files, directories = by_level[parent]
                if len(parts) == depth + 1:
                    row = material_rows.get(relative)
                    if row is None:
                        row = {
                            "path": relative,
                            "name": parts[-1],
                            "kind": "file",
                            "sizeBytes": size,
                            "owner": _owner_of(relative),
                            "bookkeeping": _is_bookkeeping(relative),
                            "tracked": relative in tracked,
                            "status": status_of(relative),
                        }
                    files.append(row)
                    continue
                child = "/".join(parts[: depth + 1])
                bucket = directories.get(child)
                if bucket is None:
                    bucket = directories[child] = {
                        "path": child,
                        "name": parts[depth],
                        "kind": "directory",
                        "sizeBytes": 0,
                        "fileCount": 0,
                        "changedCount": 0,
                        "owner": _owner_of(child),
                        # 目录行的记账status 由**里面的东西**决定，下面按孩子逐个收敛。
                        # 只要里面有一件研究产出，这个目录就不是记账 —— 否则
                        # `.research/`（里面既有框架账本、也有调度器的整个工作区）
                        # 会被整个折起来，调度器编出来的论文又一次找不到，只是这次
                        # 少埋一层。容器是不是内务，得看它装着什么。
                        "bookkeeping": True,
                        "tracked": True,
                        "status": "committed",
                    }
                bucket["sizeBytes"] = int(bucket["sizeBytes"]) + size
                bucket["fileCount"] = int(bucket["fileCount"]) + 1
                if not _is_bookkeeping(relative):
                    bucket["bookkeeping"] = False
                if status_of(relative) != "committed":
                    bucket["changedCount"] = int(bucket["changedCount"]) + 1
                    bucket["status"] = "modified"

        def listing(level: str) -> dict:
            files, directories = by_level[level]
            ordered = sorted(directories.values(), key=_listing_order) + sorted(
                files, key=_listing_order
            )
            limit = max(1, int(max_entries))
            return {
                "path": level,
                "entries": ordered[:limit],
                "totalEntries": len(ordered),
                "truncated": len(ordered) > limit,
                "totalFiles": len(every_file),
            }

        result = listing(prefix)
        if expanded:
            result["levels"] = [listing(level) for level in levels if level != prefix]
        return result

    def _resolve_worktree_file(
        self,
        project_id: str,
        relative_path: str,
        *,
        session_id: str | None = None,
        origin: str | None = None,
    ) -> tuple[str, Path]:
        """把一个仓库相对路径解析成磁盘上的真实文件。

        文本读取和字节读取共用这一处：路径穿越的判据只有一份，两条读取路径
        不会各自演化出一份略有不同的检查（两份副本里迟早只有一份被加固）。
        """
        if session_id:
            self._require_conversation_workspace(project_id, session_id)
        if origin:
            catalogue = self.workspace_catalogue(project_id)
            ws = catalogue._checked(catalogue.read())["workspaces"].get(origin)
            if not ws or ws.get("unavailable") or not session_id:
                raise ProjectRepositoryError("The original research workspace is unavailable")
            root = Path(ws["path"])
        else:
            root = Path(self.session_status(project_id, session_id).path) if session_id else self.project_path(project_id)
        safe = self._safe_relative_path(relative_path)
        candidate = (root / safe).resolve()
        if not candidate.is_relative_to(root.resolve()) or not candidate.is_file():
            raise ProjectRepositoryError(f"Project file does not exist: {safe}")
        return safe, candidate

    def read_worktree_file(
        self,
        project_id: str,
        relative_path: str,
        *,
        session_id: str | None = None,
        max_bytes: int = 200_000,
    ) -> dict[str, object]:
        safe, candidate = self._resolve_worktree_file(
            project_id, relative_path, session_id=session_id
        )
        body = candidate.read_bytes()
        binary = b"\0" in body[:8_000]
        return {
            "path": safe,
            "sizeBytes": len(body),
            "binary": binary,
            "truncated": len(body) > max_bytes,
            "content": None if binary else body[:max_bytes].decode("utf-8", errors="replace"),
        }

    def read_worktree_bytes(
        self,
        project_id: str,
        relative_path: str,
        *,
        session_id: str | None = None,
        max_bytes: int,
        origin: str | None = None,
    ) -> tuple[str, bytes]:
        """原样读出文件字节 —— 图和 PDF 只能这么读。

        `read_worktree_file` 解码成 UTF-8 字符串，遇到二进制直接返回
        `content=None`：PNG 和 PDF 在那条路上**根本取不到内容**。节点产出的图
        和论文因此在界面上只有一个文件名。

        大小上限在 `read_bytes()` **之前**用 stat 判：先读进内存再检查，等于
        任何一个大文件都能让后端把它完整加载一遍才拒绝。
        """
        safe, candidate = self._resolve_worktree_file(
            project_id, relative_path, session_id=session_id, origin=origin
        )
        size = candidate.stat().st_size
        if size > max_bytes:
            raise ProjectFileTooLargeError(
                f"文件太大，无法预览：{safe}（{size} 字节）",
                en=f"File is too large to preview: {safe} ({size} bytes)",
                size_bytes=size,
                max_bytes=max_bytes,
            )
        return safe, candidate.read_bytes()

    def ensure_session_workspace(
        self, *, project_id: str, session_id: str, base_commit: str | None,
        title: str, created_by: str, workspace_id: str | None = None,
    ) -> SessionWorkspace:
        """Attach a conversation to stable project research; no implicit branch."""
        catalogue = self.workspace_catalogue(project_id)
        catalogue.bind(self._safe_id(session_id, "session id"), workspace_id)
        workspace = self.session_status(project_id, session_id)
        materials = _materials_if_available()
        if materials is not None:
            materials.materialize(Path(workspace.path))
        return workspace




    def session_status(
        self, project_id: str, session_id: str, *, base_commit: str | None = None
    ) -> SessionWorkspace:
        """A view of the attached workspace, independent of chat creation time."""
        from app.services.research_workspaces import PRIMARY, PUBLISHED_REF
        workspace = self.workspace_catalogue(project_id).workspace(session_id)
        root = Path(workspace["path"])
        if not root.is_dir():
            raise ProjectRepositoryError(f"Research workspace is unavailable: {root}")
        published_ref = (PUBLISHED_REF if workspace["id"] == PRIMARY else
                         f"refs/research/workspaces/{workspace['id']}/published")
        fallback = workspace["base_commit"]
        if fallback is None:
            fallback = (self._git(root, "merge-base", DEFAULT_BRANCH, "HEAD")
                        if workspace["id"].startswith("legacy-") else "HEAD")
        reference = (published_ref if self._git(root, "show-ref", "--verify", published_ref, check=False)
                     else str(fallback))
        head = self._git(root, "rev-parse", "HEAD")
        base = self._git(root, "rev-parse", reference)
        counts = self._git(root, "rev-list", "--left-right", "--count", f"{base}...{head}")
        behind, ahead = (int(value) for value in counts.split())
        return SessionWorkspace(
            project_id=project_id, session_id=session_id, workspace_id=workspace["id"],
            branch=workspace["branch"], base_commit=base, head_commit=head,
            path=str(root), ahead_by=ahead, behind_by=behind,
            clean=not self._worktree_has_blocking_changes(root),
        )


    @staticmethod
    def artifact_paths(artifact_id: str, artifact_type: str, mime_type: str) -> tuple[str, str]:
        safe_artifact_id = GitProjectRepository._safe_id(artifact_id, "artifact id")
        directory = _ARTIFACT_DIRECTORIES.get(artifact_type, "other")
        extension = _MIME_EXTENSIONS.get(mime_type, ".txt")
        root = f"artifacts/{directory}/{safe_artifact_id}"
        return f"{root}/content{extension}", f"{root}/manifest.yaml"

    @classmethod
    def candidate_paths(
        cls,
        *,
        artifact_id: str,
        artifact_type: str,
        mime_type: str,
        resource_type: str,
        resource_key: str,
    ) -> tuple[str, str]:
        if resource_type == "artifact":
            return cls.artifact_paths(artifact_id, artifact_type, mime_type)
        prefix = f"{resource_type}/"
        suffix = resource_key[len(prefix) :] if resource_key.startswith(prefix) else resource_key
        suffix = cls._safe_relative_path(suffix.strip("/"))
        if not suffix:
            raise ProjectRepositoryError("Project document/config resource key has no path")
        if not PurePosixPath(suffix).suffix:
            suffix += _MIME_EXTENSIONS.get(mime_type, ".txt")
        root = "documents" if resource_type == "project_doc" else "resources/project-settings"
        safe_artifact_id = cls._safe_id(artifact_id, "artifact id")
        return f"{root}/{suffix}", f".research/resources/{safe_artifact_id}.yaml"

    def write_artifact_revision(
        self,
        *,
        project_id: str,
        session_id: str,
        artifact_id: str,
        artifact_type: str,
        name: str,
        content: str,
        mime_type: str,
        checksum: str,
        version: int,
        actor_id: str,
        change_set_id: str,
        expected_head_commit: str,
        resource_type: str = "artifact",
        resource_key: str = "",
        source_run_id: str | None = None,
        owner_node: str | None = None,
        source_attestation: dict | None = None,
        artifact_contract: dict | None = None,
    ) -> RevisionWrite:
        content_path, manifest_path = self.candidate_paths(
            artifact_id=artifact_id,
            artifact_type=artifact_type,
            mime_type=mime_type,
            resource_type=resource_type,
            resource_key=resource_key,
        )
        workspace = self.session_status(project_id, session_id)
        root = Path(workspace.path)
        evidence_paths: list[str] = []
        attestation_hash: str | None = None
        contract_hash: str | None = None
        if owner_node and source_attestation is None:
            raise ProjectRepositoryError(
                "Node-owned Project revisions require framework attestation evidence"
            )
        if (source_attestation is None) != (artifact_contract is None):
            raise ProjectRepositoryError(
                "Artifact attestation and contract must be persisted together"
            )
        if source_attestation is not None and artifact_contract is not None:
            attestation_hash = str(source_attestation.get("attestation_sha256") or "")
            contract_hash = str(artifact_contract.get("contract_sha256") or "")
            source_record_hash = str(source_attestation.get("record_sha256") or "")
            for label, value in (
                ("attestation", attestation_hash),
                ("contract", contract_hash),
                ("source record", source_record_hash),
            ):
                if not re.fullmatch(r"[0-9a-f]{64}", value):
                    raise ProjectRepositoryError(f"Artifact {label} hash must be SHA-256")
            for label, payload, hash_field, claimed_hash in (
                ("attestation", source_attestation, "attestation_sha256", attestation_hash),
                ("contract", artifact_contract, "contract_sha256", contract_hash),
            ):
                canonical_body = {key: value for key, value in payload.items() if key != hash_field}
                calculated_hash = hashlib.sha256(
                    json.dumps(
                        canonical_body,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest()
                if calculated_hash != claimed_hash:
                    raise ProjectRepositoryError(
                        f"Artifact {label} payload does not match its declared hash"
                    )
            producer = source_attestation.get("producer")
            if (
                source_attestation.get("artifact_type") != artifact_type
                or not isinstance(producer, dict)
                or producer.get("node_type") != owner_node
            ):
                raise ProjectRepositoryError(
                    "Artifact attestation does not match the Project revision identity"
                )
            safe_artifact_id = self._safe_id(artifact_id, "artifact id")
            contract_path = f".research/contracts/artifacts/{contract_hash}.json"
            attestation_path = (
                f".research/attestations/{safe_artifact_id}/{source_record_hash}.json"
            )
            evidence_paths = [contract_path, attestation_path]
        with self._project_lock(project_id):
            if self._git(root, "rev-parse", "HEAD") != expected_head_commit:
                raise ProjectRepositoryError(
                    "Session Git head changed outside Platform revision authority"
                )
            if self._worktree_has_blocking_changes(root):
                raise ProjectRepositoryError("Session worktree has uncommitted changes")
            self._write(root, content_path, content)
            if source_attestation is not None and artifact_contract is not None:
                self._write(
                    root,
                    evidence_paths[0],
                    json.dumps(
                        artifact_contract,
                        ensure_ascii=False,
                        indent=2,
                        sort_keys=True,
                    )
                    + "\n",
                )
                self._write(
                    root,
                    evidence_paths[1],
                    json.dumps(
                        source_attestation,
                        ensure_ascii=False,
                        indent=2,
                        sort_keys=True,
                    )
                    + "\n",
                )
            self._write(
                root,
                manifest_path,
                _yaml_mapping(
                    {
                        "schema_version": 1,
                        "artifact_id": artifact_id,
                        "type": artifact_type,
                        "name": name,
                        "owner_node": owner_node or "user",
                        "source_attestation_sha256": attestation_hash,
                        "artifact_contract_sha256": contract_hash,
                        "revision": version,
                        "content_sha256": checksum,
                        "mime_type": mime_type,
                        "source_session": session_id,
                        "source_run": source_run_id,
                        "resource_type": resource_type,
                        "resource_key": resource_key,
                    }
                ),
            )
            tracked_paths = [content_path, manifest_path, *evidence_paths]
            self._git(root, "add", "--", *tracked_paths)
            if not self._git(root, "diff", "--cached", "--name-only"):
                return RevisionWrite(
                    commit_sha=self._git(root, "rev-parse", "HEAD"),
                    repository_path=content_path,
                    branch=workspace.branch,
                    additions=0,
                    deletions=0,
                )
            numstat = self._git(root, "diff", "--cached", "--numstat", "--", *tracked_paths)
            additions = deletions = 0
            for line in numstat.splitlines():
                fields = line.split("\t", 2)
                if len(fields) >= 2:
                    additions += int(fields[0]) if fields[0].isdigit() else 0
                    deletions += int(fields[1]) if fields[1].isdigit() else 0
            self._git(
                root,
                "commit",
                "-m",
                f"artifact({artifact_type}): revise {name}"[:200],
                "-m",
                (
                    f"Artifact-ID: {artifact_id}\nArtifact-SHA256: {checksum}\n"
                    f"Session-ID: {session_id}\nChange-Set-ID: {change_set_id}\n"
                    f"Actor-ID: {actor_id}"
                    + (f"\nRun-ID: {source_run_id}" if source_run_id else "")
                    + (
                        f"\nArtifact-Attestation-SHA256: {attestation_hash}"
                        if attestation_hash
                        else ""
                    )
                    + (f"\nArtifact-Contract-SHA256: {contract_hash}" if contract_hash else "")
                ),
            )
            return RevisionWrite(
                commit_sha=self._git(root, "rev-parse", "HEAD"),
                repository_path=content_path,
                branch=workspace.branch,
                additions=additions,
                deletions=deletions,
            )

    @classmethod
    def tracked_paths_for_version(
        cls,
        *,
        artifact_id: str,
        artifact_type: str,
        mime_type: str,
        resource_type: str,
        resource_key: str,
    ) -> tuple[str, str]:
        return cls.candidate_paths(
            artifact_id=artifact_id,
            artifact_type=artifact_type,
            mime_type=mime_type,
            resource_type=resource_type,
            resource_key=resource_key,
        )

    def write_receipt(
        self,
        *,
        project_id: str,
        session_id: str,
        artifact_id: str,
        revision_hash: str,
        receipt_type: str,
        receipt_hash: str,
        payload: dict,
        actor_id: str,
        expected_head_commit: str,
    ) -> RevisionWrite:
        artifact_id = self._safe_id(artifact_id, "artifact id")
        receipt_type = self._safe_id(receipt_type, "receipt type")
        if not re.fullmatch(r"[0-9a-f]{64}", revision_hash):
            raise ProjectRepositoryError("Artifact revision hash must be SHA-256")
        if not re.fullmatch(r"[0-9a-f]{64}", receipt_hash):
            raise ProjectRepositoryError("Receipt hash must be SHA-256")
        receipt_material = dict(payload)
        receipt_material.pop("issued_at", None)
        calculated_receipt_hash = hashlib.sha256(
            json.dumps(
                receipt_material,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        if calculated_receipt_hash != receipt_hash:
            raise ProjectRepositoryError("Receipt payload does not match its declared hash")
        relative = (
            f"receipts/{artifact_id}/{revision_hash}/{receipt_type}__{receipt_hash[:16]}.json"
        )
        workspace = self.session_status(project_id, session_id)
        root = Path(workspace.path)
        with self._project_lock(project_id):
            if self._git(root, "rev-parse", "HEAD") != expected_head_commit:
                raise ProjectRepositoryError(
                    "Session Git head changed outside Platform receipt authority"
                )
            if self._worktree_has_blocking_changes(root):
                raise ProjectRepositoryError("Session worktree has uncommitted changes")
            content = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            self._write(root, relative, content)
            self._git(root, "add", "--", relative)
            if self._git(root, "diff", "--cached", "--name-only"):
                self._git(
                    root,
                    "commit",
                    "-m",
                    f"receipt({receipt_type}): {artifact_id}",
                    "-m",
                    (
                        f"Artifact-ID: {artifact_id}\nArtifact-SHA256: {revision_hash}\n"
                        f"Receipt-SHA256: {receipt_hash}\nSession-ID: {session_id}\n"
                        f"Actor-ID: {actor_id}"
                    ),
                )
            return RevisionWrite(
                commit_sha=self._git(root, "rev-parse", "HEAD"),
                repository_path=relative,
                branch=workspace.branch,
                additions=len(content.splitlines()),
                deletions=0,
            )

    @staticmethod
    def _safe_relative_path(value: str) -> str:
        path = PurePosixPath(value)
        if (
            not value.strip()
            or str(path) == "."
            or path.is_absolute()
            or ".." in path.parts
            or ".git" in path.parts
        ):
            raise ProjectRepositoryError(f"Unsafe repository path: {value!r}")
        return str(path)

    def diff(
        self,
        *,
        project_id: str,
        session_id: str,
        paths: list[str] | None = None,
        max_bytes: int = 200_000,
    ) -> RepositoryDiff:
        """会话相对 main 的补丁正文 —— **按预算出**，读多少算多少。

        从前这里先让 git 生成整份补丁、再对每个改动文件读 1MB 样本扫密钥、最后
        在 Python 里截到 `max_bytes`。三步全部与工作区体量成正比：一个把日志
        tar 解成 9048 个文件的会话，补丁正文 1.83 GB，一次调用 35 秒，而它挂在
        会话列表 5 秒一次的轮询上，整台后端以 35 秒为量子停摆（2026-09-09 node20）。

        现在：先要名单（`--name-only`，与内容体量无关），再**逐文件**要补丁，
        攒够 `max_bytes` 就停并标 `truncated`。计数只描述这份补丁本身 ——
        「改了多少文件」另有 `changed_paths`，它不读内容。

        密钥扫描不在这里：那是写边界（checkpoint）的闸；读侧再扫一遍是同一道
        闸的抄件，代价随每次读放大。
        """
        workspace = self.session_status(project_id, session_id)
        source = Path(workspace.path)
        safe_paths = [self._safe_relative_path(path) for path in (paths or [])]
        session_record = (
            f".research/orchestration/sessions/{self._safe_id(session_id, 'session_id')}.yaml"
        )
        selected_pathspecs = safe_paths or [".", f":(exclude){session_record}"]
        comparison = self.session_status(project_id, session_id).base_commit
        tracked = sorted(
            {
                self._safe_relative_path(path)
                for path in self._git(
                    source, "diff", "--name-only", "--no-renames", "-z", comparison, "--", *selected_pathspecs,
                ).split("\0")
                if path
            }
        )
        untracked = sorted(
            {
                self._safe_relative_path(path)
                for path in self._git(
                    source, "ls-files", "--others", "--exclude-standard", "-z",
                    "--", *selected_pathspecs, check=False,
                ).split("\0")
                if path
            }
            - set(tracked)
        )
        git_diff = (
            "-c", f"diff.bigFileThreshold={settings.project_git_max_blob_bytes}",
            "diff", "--no-ext-diff", "--unified=3",
        )
        chunks: list[str] = []
        budget = max_bytes
        truncated = False
        for relative, is_tracked in [(p, True) for p in tracked] + [(p, False) for p in untracked]:
            candidate = source / relative
            if not is_tracked and not candidate.is_file():
                continue
            # 超过 blob 上限的文件只报身份不出正文：它本来就进不了 Git（checkpoint 会
            # 排除它），补丁里也不该把几十 MB 的内容读出来。stat 一次，不读内容。
            if candidate.is_file() and candidate.stat().st_size > settings.project_git_max_blob_bytes:
                text = (
                    f"diff --git a/{relative} b/{relative}\n"
                    f"--- a/{relative}\n+++ b/{relative}\n@@ -0,0 +0,0 @@\n"
                    " [content withheld: exceeds the Git blob limit; register external storage]"
                )
            else:
                text = (
                    self._git(source, *git_diff, comparison, "--", relative)
                    if is_tracked
                    else self._git(
                        source, *git_diff, "--no-index", "--", "/dev/null", relative, check=False
                    )
                )
            if not text:
                continue
            encoded = text.encode("utf-8")
            if len(encoded) > budget:
                truncated = True
                if not chunks:
                    chunks.append(encoded[:budget].decode("utf-8", errors="ignore"))
                break
            chunks.append(text)
            budget -= len(encoded) + 1
        raw = "\n".join(chunks)
        if truncated:
            raw += "\n... diff truncated ...\n"
        lines = raw.splitlines()
        additions = sum(1 for line in lines if line.startswith("+") and not line.startswith("+++"))
        deletions = sum(1 for line in lines if line.startswith("-") and not line.startswith("---"))
        files_changed = sum(1 for line in lines if line.startswith("diff --git "))
        return RepositoryDiff(raw, additions, deletions, files_changed, truncated)


    def commit_with_trailer(self, project_id: str, trailer: str, value: str) -> str | None:
        """main 上有没有带这条 trailer 的提交 —— 有就返回它的 sha。

        ## 为什么幂等判据该在 git 上

        「这一轮交付过没有」从前问的是 `project_revisions` 表里有没有一行带特定
        message 的记录。可 manifest 里白纸黑字写着 `authority: git` —— 表是投影。
        判据建在投影上，投影和事实分叉时不报错，只是悄悄地重复交付或永不交付。

        `publish_linear` 早就是这么判的（`Change-Set-ID:` trailer + `--grep`）。
        这里只是把交付这条路也搬到同一把尺子上。
        """
        repo = self.project_path(project_id)
        publication_filter = (["--all-match", "--grep=^Research-Publication: true$"]
                              if trailer == "Change-Set-ID" else [])
        found = self._git(
            repo, "log", DEFAULT_BRANCH, "--format=%H", *publication_filter, "--grep",
            f"^{trailer}: {value}$", "-n", "1", check=False,
        )
        if not found and trailer == "Change-Set-ID":
            data = self.workspace_catalogue(project_id).read()
            anchor = data.get("workspaces", {}).get("primary", {}).get("base_commit")
            if anchor:
                found = self._git(repo, "log", anchor, "--format=%H", "--grep",
                                  f"^{trailer}: {value}$", "-n", "1", check=False)
        return found.splitlines()[0] if found else None


    def _paths_between(self, root: Path, before: str, after: str) -> set[str]:
        if before == after:
            return set()
        return {
            self._safe_relative_path(path)
            for path in self._git(
                root, "diff", "--name-only", "--no-renames", "-z", before, after, "--"
            ).split("\0")
            if path.strip()
        }

    def paths_differing_from_main(self, project_id: str, session_id: str) -> list[str]:
        """此刻会话与 main **内容确实不一样**的文件（两点 diff）。

        与"这个会话改过哪些"（三点 diff，相对分叉点）不是一回事：把 main 那一版
        取回来之后，文件仍然出现在三点 diff 里（相对分叉点确实变了），但它和 main
        已经一模一样 —— 那就不再是冲突。

        2026-09-05 真机点验抓到的：只用三点 diff 判冲突，"用项目那一版"解决完
        之后冲突还挂在那里，永远解不掉。
        """
        workspace = self.session_status(project_id, session_id)
        return sorted(self._paths_between(Path(workspace.path), DEFAULT_BRANCH, "HEAD"))


    def _published_session_source(
        self, repo: Path, session_id: str, session_head: str, main_head: str,
    ) -> tuple[str, str] | None:
        """Find a graph-bound publication, never infer authority from a label.

        The source may remain off main after a linear publish. Both the actual
        source ancestry and the actual publication ancestry must still hold.
        """
        candidates = self._git(
            repo, "log", main_head, "--topo-order", "--format=%H", "--all-match",
            "--fixed-strings", f"--grep=Session-ID: {session_id}",
            "--grep=Session-Source-Commit:",
        ).splitlines()
        for publication in candidates:
            fields: dict[str, list[str]] = {}
            for line in self._git(
                repo, "show", "-s", "--format=%(trailers:only,unfold)", publication,
            ).splitlines():
                key, separator, value = line.partition(":")
                if separator:
                    fields.setdefault(key, []).append(value.strip())
            sources = fields.get("Session-Source-Commit", [])
            if (fields.get("Session-ID") != [session_id]
                    or len(sources) != 1
                    or len(fields.get("Change-Set-ID", [])) != 1
                    or not fields["Change-Set-ID"][0]):
                continue
            source = sources[0]
            if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", source):
                continue
            if self._git(repo, "cat-file", "-t", source, check=False) != "commit":
                continue
            source_ancestor, _ = self._git_exit_code(
                repo, "merge-base", "--is-ancestor", source, session_head,
            )
            publication_ancestor, _ = self._git_exit_code(
                repo, "merge-base", "--is-ancestor", publication, main_head,
            )
            if source_ancestor == 0 and publication_ancestor == 0:
                return source, publication
        return None

    def session_change_paths(self, project_id: str, session_id: str) -> tuple[list[str], list[str]]:
        return (self.changed_paths(project_id, session_id),
                self.paths_changed_on_main_since(project_id, session_id))

    def session_paths_and_conflicts(
        self, workspace: SessionWorkspace,
    ) -> tuple[list[str], list[str]]:
        """Use the observed commits for this read. Publication rechecks both heads separately."""
        ours = self._workspace_changed_paths(workspace)
        # The native ledger merges by record identity, not by the shared filename.
        candidates = set(ours) - {self._LEDGER_RELATIVE}
        if not candidates:
            return ours, []
        repo = self.project_path(workspace.project_id)
        main = self._git(repo, "rev-parse", DEFAULT_BRANCH)
        if main == workspace.head_commit or main == workspace.base_commit:
            return ours, []
        candidates &= self._paths_between(repo, workspace.base_commit, main)
        if candidates:
            candidates &= self._paths_between(Path(workspace.path), main, workspace.head_commit)
        return ours, sorted(candidates)

    def paths_changed_on_main_since(self, project_id: str, session_id: str) -> list[str]:
        """从这个会话分出去之后，main 上又改了哪些文件。

        与 `changed_paths`（会话这边改了哪些）取交集，就是**冲突**：两边动了
        同一个文件。这是 git 世界里冲突的定义 —— 从前它是「manifest 里同一个
        resource_key 的版本对不上」，那是在 git 之上又建了一套资源级的版本模型。
        """
        repo = self.project_path(project_id)
        base = self.session_status(project_id, session_id).base_commit
        return sorted(self._paths_between(repo, base, DEFAULT_BRANCH))


    def take_main_version(self, project_id: str, session_id: str, path: str) -> str:
        """把 main 上那一版取回会话工作区并提交 —— 「用项目那一版」的实现。

        另一个选项（「用我这一版」）不需要任何动作：发布本来就是把会话的路径
        回放到 main 上，会话那一版自然胜出。所以那条路**什么都不做**才是对的，
        造一条空记录只是为了让两边看起来对称。
        """
        safe = self._safe_relative_path(path)
        workspace = self.session_status(project_id, session_id)
        root = Path(workspace.path)
        with self._project_lock(project_id):
            self._git(root, "checkout", DEFAULT_BRANCH, "--", safe)
            if not self._git(root, "status", "--porcelain", "--", safe):
                return workspace.head_commit
            self._git(root, "add", "--", safe)
            self._configure_identity(root)
            self._git(root, "commit", "-m", f"Take project version of {safe}")
            return self._git(root, "rev-parse", "HEAD")

    def changed_paths(self, project_id: str, session_id: str) -> list[str]:
        """All committed Session paths that differ from canonical main."""
        return self._workspace_changed_paths(self.session_status(project_id, session_id))

    def _workspace_changed_paths(self, workspace: SessionWorkspace) -> list[str]:
        session_id = self._safe_id(workspace.session_id, "session_id")
        paths = self._paths_between(
            Path(workspace.path), workspace.base_commit, workspace.head_commit
        )
        paths.discard(f".research/orchestration/sessions/{session_id}.yaml")
        return sorted(paths)


    @staticmethod
    def _secret_like(content: bytes) -> bool:
        sample = content[:1_000_000]
        patterns = (
            b"-----BEGIN PRIVATE KEY-----",
            b"-----BEGIN RSA PRIVATE KEY-----",
            b"-----BEGIN OPENSSH PRIVATE KEY-----",
        )
        return any(pattern in sample for pattern in patterns) or bool(
            re.search(rb"(?<![A-Za-z0-9_])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9_])", sample)
        )

    def _validate_checkpoint_paths(
        self,
        root: Path,
        *,
        project_id: str,
        node_type: str,
        run_id: str,
        workspace_prefix: str,
        paths: list[str],
        root_file_hashes: dict[str, str] | None = None,
    ) -> CheckpointSelection:
        node_type = NODE_TYPE_ALIASES.get(node_type, node_type)
        canonical = self.project_path(project_id)
        policy_text = self._git(canonical, "show", f"{DEFAULT_BRANCH}:access/nodes.yaml")
        policy = yaml.safe_load(policy_text) or {}
        policy_node = {
            "_curator": "memory_curator",
            "_reviewer": "reviewer",
            "_orchestrator": "orchestrator",
        }.get(node_type, node_type)
        policies = policy.get("nodes") or {}
        node_policy = policies.get(policy_node)
        if node_policy is None:
            node_policy = next((policies[old] for old, new in NODE_TYPE_ALIASES.items()
                                if new == policy_node and old in policies), {})
        node_policy = node_policy or {}
        allowed = tuple(
            self._safe_relative_path(str(value)) for value in (node_policy.get("write") or [])
        )
        if not allowed:
            extension = policy.get("extensions") or {}
            extension_root = self._safe_relative_path(
                str(extension.get("root") or "runs/extensions")
            )
            safe_node = self._safe_id(node_type, "extension node type")
            safe_run = self._safe_id(run_id, "extension run id")
            allowed = (f"{extension_root}/{safe_node}/{safe_run}",)
        declared_prefix = self._safe_relative_path(workspace_prefix)
        if declared_prefix not in allowed:
            raise ProjectRepositoryError(
                f"Node workspace does not match canonical ownership: {declared_prefix}"
            )
        prefixes = tuple(PurePosixPath(value) for value in allowed)
        # 路径**数量**没有上限：数量唯一的真实约束是 argv 长度，那是实现细节，
        # 由 `_chunk_paths_for_argv` 消化。体量的约束在下面按目录算。
        safe_paths = sorted({self._safe_relative_path(path) for path in paths})
        if not safe_paths:
            return CheckpointSelection([], (), ())
        oversized: list[tuple[str, int]] = []
        sizes: dict[str, int] = {}
        for relative in safe_paths:
            if len(relative.encode("utf-8")) > 1_000:
                raise ProjectRepositoryError("Node workspace checkpoint path is too long")
            parsed = PurePosixPath(relative)
            candidate = root / relative
            if not any(parsed.is_relative_to(prefix) for prefix in prefixes):
                if not (policy_node == "orchestrator" and candidate.is_file()
                        and (len(parsed.parts) == 1 or relative in (root_file_hashes or {}))
                        and harness_module("core.project_workspace").ordinary_workspace_file(root, candidate)):
                    raise ProjectRepositoryError(
                        f"Node workspace change escaped its owned Project directory: {relative}"
                    )
            if candidate.is_symlink():
                raise ProjectRepositoryError(
                    f"Node workspace checkpoint cannot contain a symlink: {relative}"
                )
            if candidate.is_file():
                size = candidate.stat().st_size
                if size > settings.project_git_max_blob_bytes:
                    # 排除，不是抛。违规分两类：越界写 / 符号链接 / 像凭据是
                    # **契约违规**，必须硬拒；文件太大不是违规，是"这个文件不
                    # 适合进 Git"。抛出去的代价是整次 checkpoint 全挂（2026-08-11：
                    # 一个 150MB 的轨迹让 experiment 的每一次 checkpoint 都失败，
                    # 9 份日志一次都没进 Git）。**全损严格劣于丢一个文件。**
                    oversized.append((relative, size))
                    continue
                with candidate.open("rb") as source_file:
                    sample = source_file.read(1_000_000)
                if self._secret_like(sample):
                    raise ProjectRepositoryError(
                        f"Project file resembles a private credential and cannot be committed: "
                        f"{relative}"
                    )
                sizes[relative] = size
        # 同一规矩再往上一层：**一个目录**也可能"不适合进 Git"。一份解开的数据集
        # 是几千个各自不大的文件（2026-09-09：4492 个日志、897MB，两份副本），
        # 逐文件的上限看不见它，而它一旦进了会话分支，每一次"这个会话改了什么"
        # 都要跟它成正比。目录是数据集的单位，所以按节点目录下的**第一层子目录**
        # 汇总；超预算的整个目录排除并如实上报，让节点知道该走 `extract_material`
        # 把数据放进材料池（gitignored，按内容寻址）。
        totals: dict[str, tuple[int, int]] = {}
        owners: dict[str, str] = {}
        for relative, size in sizes.items():
            parsed = PurePosixPath(relative)
            for prefix in prefixes:
                if parsed.is_relative_to(prefix):
                    below = parsed.relative_to(prefix).parts
                    if len(below) >= 2:
                        directory = str(prefix / below[0])
                        owners[relative] = directory
                        count, total = totals.get(directory, (0, 0))
                        totals[directory] = (count + 1, total + size)
                    break
        bulk = sorted(
            (directory, total, count)
            for directory, (count, total) in totals.items()
            if total > settings.project_git_max_tree_bytes
        )
        excluded_dirs = {directory for directory, _, _ in bulk}
        excluded = {path for path, _ in oversized} | {
            path for path, directory in owners.items() if directory in excluded_dirs
        }
        return CheckpointSelection(
            [p for p in safe_paths if p not in excluded], tuple(oversized), tuple(bulk)
        )

    def revert_last_session_commit(
        self, *, project_id: str, session_id: str
    ) -> dict[str, object]:
        """撤销本会话最近一次写 —— 用 **revert**，不是恢复文件备份。

        为什么不是"从 .history 恢复那个文件"（CLI 的 /undo 一直是那样做的）：

        1. **粒度错了。** 一次平台操作往往同时写产物、索引、账本；单独把产物
           回滚回去，会造出一个**从未存在过的状态**（产物是旧的、索引是新的）。
           Git 的单位是 commit = 一次操作，回不出不一致。
        2. **语义错了。** 本仓自己的规矩是"撤销 = 留痕的反向操作，不是删除"
           （CLI 在 KB claim 的撤销提示里就是这么写的）。revert 生成一个新
           commit，历史完整；覆盖文件则是抹掉证据。
        3. v2.1 之后工作区**就是** Git，再维护一套 `.history` 是第二个真相源。

        `.history` 那一套仍然保留，但**只服务 CLI 的独立运行**（那里没有 Git
        工作区，文件备份是唯一可行的撤销）。两者底座不相交，所以不是分叉。
        见 `chat.py:_cmd_undo` 的对照说明与边界条件。

        冻结产物不许回滚：那是预注册防篡改语义，故意不给绕。
        """
        workspace = self.session_status(project_id, session_id)
        root = Path(workspace.path)
        with self._project_lock(project_id):
            head = self._git(root, "rev-parse", "HEAD").strip()
            base = (workspace.base_commit or "").strip()
            if not head or head == base:
                raise UndoRefused("这个会话还没有可撤销的改动",
                                  en="This Session has no changes to undo yet")
            parents = self._git(root, "rev-list", "--parents", "-n", "1", head).split()
            if len(parents) < 2:
                raise UndoRefused("这是最早的一次改动，无法撤销",
                                  en="This is the first change, so it cannot be undone")
            changed = [
                path
                for path in self._git(
                    root, "diff", "--name-only", "--no-renames", "-z", f"{head}~1", head
                ).split("\0")
                if path
            ]
            frozen = self._frozen_register(root)
            blocked = sorted(path for path in changed if path in frozen)
            if blocked:
                raise UndoRefused(
                    "这次改动涉及已定稿的成果，无法撤销："
                    + "、".join(blocked[:5]),
                    en="This change touches finalized outputs, so it cannot be undone: " + ", ".join(blocked[:5]),
                )
            # 工作区脏就不能 revert（git 自己会拒，但它抛的是 128 + 一段英文）。
            # 提前检查，把它变成一句能照做的话 —— 报错不给下一步，等于只告诉
            # 用户"坏了"。
            # porcelain 每行是 `XY<空格>路径`，X/Y 各一字符。按固定下标切会在
            # 某些状态码下吃掉路径首字母（实测切出 "ypothesis/..."）—— 报错里
            # 给一个**错的路径**比不给更坏，所以按状态位长度切再 strip。
            dirty = [
                line[2:].strip()
                for line in self._git(root, "status", "--porcelain").splitlines()
                if line.strip()
            ]
            if dirty:
                raise UndoRefused(
                    "工作区还有未保存的改动，撤销会覆盖它们。请等这次执行结束（结束时会自动保存），"
                    "或先处理这些文件："
                    + "、".join(dirty[:5])
                    + ("…" if len(dirty) > 5 else ""),
                    en="The workspace has unsaved changes that undo would overwrite. Wait for this run "
                       "to finish (it saves automatically when it ends), or deal with these files first: "
                       + ", ".join(dirty[:5]) + ("…" if len(dirty) > 5 else ""),
                )
            subject = self._git(root, "log", "-1", "--format=%s", head).strip()
            self._configure_identity(root)
            self._git(root, "revert", "--no-edit", "--no-commit", head)
            # 与正常提交同一条冻结守卫：revert 也可能把冻结路径改回去。
            self._enforce_frozen_register(root)
            self._git(
                root, "commit", "-m",
                f"Revert: {subject}"[:200],
                "--allow-empty",
            )
            new_head = self._git(root, "rev-parse", "HEAD").strip()
        return {
            "revertedCommit": head,
            "revertedSubject": subject,
            "headCommit": new_head,
            "changedPaths": changed[:50],
        }

    #: 平台提交时配在 worktree 上的身份（见 `_ensure_worktree_identity`）。
    #: 节点**没有**提交能力（改写历史的 git 在命令闸口硬拒），所以这个身份
    #: 加上 Session-ID trailer 就是"这条提交是平台做的"的机械证据。
    PLATFORM_COMMITTER_EMAIL = "research-platform@localhost"

    def _commits_not_made_by_platform(
        self, root: Path, *, expected: str, current: str, session_id: str
    ) -> list[str]:
        """`expected..current` 之间，哪些提交不是平台自己做的？空列表 = 全是平台做的。

        ## 为什么判据要从"DB 记得对不对"换成"这些提交是谁做的"

        原来的判据是 `current_head != expected_head_commit` 就一律拒绝。但那个
        expected 来自 `SessionProjection.git_head_commit_sha` —— 一条**写进 DB
        之后才生效**的记录，而 Git 提交在 `checkpoint_session_workspace` 返回的
        那一刻就已经落地了。两者之间隔着一段可以失败的代码（见 local_execution
        里 checkpoint 与 `db.commit()` 之间的 on_progress 推送：客户端一断开
        它就抛）。于是：

            Git 里有了提交（不可撤销）  +  DB 没记住   =  永久分叉
            下一次 checkpoint 拿陈旧的 expected 一比 → fail-closed → 整个 turn 炸
            → session failed，而且**再也自己好不了**

        2026-08-13 E2E v26 实测代价：平台 14:14 自己提交了一个 checkpoint，
        19:50 下一次 checkpoint 把**自己那条提交**判成外人，会话当场失败；
        而那时 8.9 小时的模拟还在跑，跑完时已经没有任何东西在看着它。

        新判据不依赖任何"希望被保存下来的记录"，只看 Git 里可重新读出来的事实：
        节点没有提交能力，所以 expected..current 之间只要**每一条都是平台做的**，
        就说明 DB 只是落后了，采纳磁盘 HEAD 继续即可。反之只要有一条不是，
        那才是真越权，照旧拒绝 —— 并且**指名是哪几条**，否则调用方只能重试。
        """
        if not expected:
            # 没有期望值（首次 checkpoint / 记录从未写成）——没有可比对的基线，
            # 不构成"有人越权"的证据。
            return []
        # 历史被改写（expected 不再是祖先）是最严重的形态：它意味着已经提交的
        # 东西被人动过。这种情况下**不看提交者是谁**，一律拒绝。
        rc, _ = self._git_exit_code(root, "merge-base", "--is-ancestor", expected, current)
        if rc != 0:
            return [f"{expected[:12]}..{current[:12]} (history rewritten or unrelated)"]
        raw = self._git(
            root, "log", "--format=%H%x1f%ce%x1f%B%x1e", f"{expected}..{current}"
        )
        foreign: list[str] = []
        for record in raw.split("\x1e"):
            record = record.strip("\n")
            if not record.strip():
                continue
            parts = record.split("\x1f")
            if len(parts) < 3:
                foreign.append(record[:12] + " (unreadable)")
                continue
            sha, committer_email, body = parts[0], parts[1], parts[2]
            descriptor = root / ".research/workspace.json"
            attributed = f"Session-ID: {session_id}" in body if session_id else False
            if descriptor.is_file():
                workspace_id = json.loads(descriptor.read_text())["workspace_id"]
                catalogue_path = json.loads(descriptor.read_text()).get("runtime_catalogue")
                bindings = json.loads(Path(catalogue_path).read_text()).get("sessions", {}) if catalogue_path else {}
                attributed = (
                    f"Workspace-ID: {workspace_id}" in body
                    or (workspace_id == "primary" and "Operation-ID: " in body)
                    or any(
                        f"Session-ID: {actor}" in body and binding["workspace_id"] == workspace_id
                        for actor, binding in bindings.items()
                    )
                )
            elif "Operation-ID: " in body or "Workspace-ID: primary" in body:
                attributed = True
            platform_made = committer_email == self.PLATFORM_COMMITTER_EMAIL and attributed
            if not platform_made:
                foreign.append(f"{sha[:12]} by {committer_email or '<unknown>'}")
        return foreign

    def _git_exit_code(self, cwd: Path, *args: str) -> tuple[int, str]:
        """需要看**退出码**的 git 调用（`merge-base --is-ancestor` 靠退出码表态）。

        `_git(check=False)` 只把 stdout 还给调用方 —— 拿它判"是不是祖先"会永远
        得到空串，判据静默失效。这类"用错通道所以门是哑的"踩过不止一次。
        """
        _refuse_the_event_loop_thread(args[0] if args else "git")
        try:
            result = _run_git([self.git, *args], cwd=cwd, env=None, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ProjectRepositoryError("Git operation failed: merge-base") from exc
        return result.returncode, result.stdout

    def checkpoint_session_workspace(
        self,
        *,
        project_id: str,
        session_id: str,
        node_type: str,
        run_id: str,
        run_status: str,
        workspace_prefix: str,
        paths: list[str],
        expected_head_commit: str,
        root_file_hashes: dict[str, str] | None = None,
    ) -> WorkspaceCheckpoint:
        """Commit one node outcome through the Platform-owned Git boundary.

        Completion and publication are deliberately separate.  Useful partial
        work, blocker reports, and failed attempts remain visible on the
        Session branch instead of being hidden under audit refs or deleted.
        The node reports paths but never receives Git authority.
        """
        workspace = self.session_status(project_id, session_id)
        return self._checkpoint_worktree(
            project_id=project_id,
            session_id=session_id,
            root=Path(workspace.path),
            branch=workspace.branch,
            node_type=node_type,
            run_id=run_id,
            run_status=run_status,
            workspace_prefix=workspace_prefix,
            paths=paths,
            expected_head_commit=expected_head_commit,
            root_file_hashes=root_file_hashes,
        )

    def checkpoint_child_lane(
        self,
        *,
        project_id: str,
        session_id: str,
        lane_id: str,
        node_type: str,
        run_id: str,
        run_status: str,
        workspace_prefix: str,
        paths: list[str],
    ) -> WorkspaceCheckpoint:
        """lane 里的 checkpoint —— 与 session 那条**同一份实现**（RFC P2-a）。

        两条到达路径逐字做同一件事，所以只有一份实现。各写一份的下场是可以
        预演的：lane 那份少走一次冻结账本、或者少一条 trailer，于是"子节点跑
        出来的历史"和"父节点跑出来的历史"在库里长得不一样，而两边都不报错。

        ## 它**没有** `expected_head_commit` 参数

        session 那条的 expected 来自 DB 里的一行（会落后、会分叉，D6 那次事故
        就出在它身上）。lane 不需要那份记录：基线是 `merge-base(session, lane)`
        —— 从 Git 现算，不可能陈旧。「不可撤销的事发生后，别把判据建在希望被
        保存下来的记录上」。
        """
        repo = self.project_path(project_id)
        root = self.lane_path(project_id, session_id, lane_id)
        branch = self.lane_branch(session_id, lane_id)
        if not root.is_dir():
            raise ProjectRepositoryError(f"Child lane is not open: {lane_id}")
        return self._checkpoint_worktree(
            project_id=project_id,
            session_id=session_id,
            root=root,
            branch=branch,
            node_type=node_type,
            run_id=run_id,
            run_status=run_status,
            workspace_prefix=workspace_prefix,
            paths=paths,
            expected_head_commit=self._git(
                repo, "merge-base", self.session_branch(project_id, session_id), branch
            ),
        )

    def _checkpoint_worktree(
        self,
        *,
        project_id: str,
        session_id: str,
        root: Path,
        branch: str,
        node_type: str,
        run_id: str,
        run_status: str,
        workspace_prefix: str,
        paths: list[str],
        expected_head_commit: str,
        root_file_hashes: dict[str, str] | None = None,
    ) -> WorkspaceCheckpoint:
        safe_run_id = re.sub(r"[^A-Za-z0-9._-]+", "-", str(run_id)).strip("-.")[:128]
        safe_node = re.sub(r"[^A-Za-z0-9._-]+", "-", str(node_type)).strip("-.")[:128]
        if not safe_run_id or not safe_node:
            raise ProjectRepositoryError("Node checkpoint identity is invalid")
        with self._project_lock(project_id):
            current_head = self._git(root, "rev-parse", "HEAD")
            if current_head != expected_head_commit:
                foreign = self._commits_not_made_by_platform(
                    root,
                    expected=expected_head_commit,
                    current=current_head,
                    session_id=session_id,
                )
                if foreign:
                    raise ProjectRepositoryError(
                        "Session Git head changed outside Platform checkpoint authority: "
                        + ", ".join(foreign[:5])
                    )
                # 全是平台自己做的提交 —— 说明 DB 那条记录**落后了**，不是有人越权。
                # 采纳磁盘上的 HEAD 继续。见 `_commits_not_made_by_platform` 的说明。
                log.warning(
                    "session %s: adopting on-disk head %s over stale expectation %s "
                    "(all intervening commits are Platform-made)",
                    session_id, current_head[:12], (expected_head_commit or "<none>")[:12],
                )
            selection = self._validate_checkpoint_paths(
                root,
                project_id=project_id,
                node_type=node_type,
                run_id=run_id,
                workspace_prefix=workspace_prefix,
                paths=paths,
                root_file_hashes=root_file_hashes,
            )
            safe_paths = list(selection.paths)
            root_blobs = {}
            if node_type in {"orchestrator", "_orchestrator"}:
                for name in selection.paths:
                    if PurePosixPath(name).is_relative_to(PurePosixPath(workspace_prefix)):
                        continue
                    blob = self._root_delivery_blob(root, name, (root_file_hashes or {}).get(name))
                    if blob:
                        root_blobs[name] = blob
                    else:
                        safe_paths.remove(name)
            # Native bodies and their existing identity ledger are one output.
            # This is host-owned bookkeeping, not a model-writable extra scope.
            if (root / self._LEDGER_RELATIVE).is_file():
                ledger = ledger_module()
                history_paths = [ledger.study_blob_path(row["study_blob"]) for row in
                                 ledger.workspace_store(root).rows() if row.get("study_blob") == row.get("sha256")
                                 and row.get("study_blob")]
                safe_paths = list(dict.fromkeys([*safe_paths, self._LEDGER_RELATIVE, *history_paths]))
            dirty: set[str] = set()
            for chunk in _chunk_paths_for_argv(safe_paths):
                dirty.update(
                    self._git(
                        root, "--literal-pathspecs",
                        "status",
                        "--porcelain=v1",
                        "--untracked-files=all",
                        "--",
                        *chunk,
                    )
                    .strip()
                    .splitlines()
                )
            dirty.discard("")
            if not dirty:
                return WorkspaceCheckpoint(
                    commit_sha=None,
                    branch=branch,
                    paths=tuple(),
                    status=run_status,
                    oversized_excluded=selection.oversized,
                    bulk_excluded=selection.bulk,
                )
            message = f"node({safe_node}): checkpoint {safe_run_id}"
            trailers = (
                f"Node-Type: {safe_node}\nRun-ID: {safe_run_id}\n"
                f"Workspace-ID: {self.workspace_catalogue(project_id).workspace(session_id)['id']}\nSession-ID: {session_id}\nRun-Status: {run_status}"
            )
            if self._git(root, "diff", "--cached", "--name-only"):
                raise ProjectRepositoryError("Session worktree has unrelated staged changes")
            for chunk in _chunk_paths_for_argv([path for path in safe_paths if path not in root_blobs]):
                self._git(root, "--literal-pathspecs", "add", "--all", "--", *chunk)
            for name, (mode, oid) in root_blobs.items():
                self._git(root, "update-index", "--add", "--cacheinfo", f"{mode},{oid},{name}")
            frozen_violations = self._enforce_frozen_register(root)
            if not self._git(root, "diff", "--cached", "--name-only"):
                return WorkspaceCheckpoint(
                    commit_sha=None,
                    branch=branch,
                    paths=tuple(),
                    status=run_status,
                    frozen_violations=frozen_violations,
                    oversized_excluded=selection.oversized,
                    bulk_excluded=selection.bulk,
                )
            self._git(root, "commit", "-m", message, "-m", trailers)
            commit = self._git(root, "rev-parse", "HEAD")
            return WorkspaceCheckpoint(
                commit_sha=commit,
                branch=branch,
                paths=tuple(safe_paths),
                status=run_status,
                frozen_violations=frozen_violations,
                oversized_excluded=selection.oversized,
                bulk_excluded=selection.bulk,
            )

    #: 记录账本的位置（唯一定义在 app.services.frozen_register）。
    _LEDGER_RELATIVE = frozen_register.LEDGER_RELATIVE

    def _frozen_register(self, root: Path) -> dict[str, str]:
        """全 worktree 扫账本 → {相对路径: 冻结时内容 sha256}。

        判读实现在 `app.services.frozen_register`（纯 stdlib，零 app 依赖）——
        它是 harness `core.ledger.RecordStore.pinned` 的镜像，两边由
        `tests/test_frozen_register_contract.py` 钉住。拆成独立模块是为了那条
        契约测试在**两边的 CI**里都 import 得进来：长在本模块里时它会经
        `app.config` 拉起 pydantic_settings，harness 的 job 不装后端依赖，
        守卫于是只能 skip —— 而 skip 不是红色，没人会看见。
        """
        return frozen_register.scan_worktree(root)

    def _enforce_frozen_register(self, root: Path) -> tuple[tuple[str, str], ...]:
        """冻结路径的改动不许进 commit。在 `git add` 之后、commit 之前调用。

        对每个已暂存、且在登记表里的路径：内容 hash 与登记不符时 ——
        - HEAD 里的版本能对上登记 hash → `checkout HEAD -- path`，把工作区和
          暂存区都恢复成冻结内容（可验证的还原，改动彻底消失）；
        - HEAD 也对不上（守卫上线前漏进去的历史）→ 只 `reset` 出暂存区，改动
          留在工作区但进不了库，等人处理。
        守卫拿不到登记表就当没有（空表 = 无冻结承诺，不拦任何东西）；但登记
        表**本身**的行只增不改 —— 它也是冻结路径的一部分吗？不是：追加新冻结
        条目是合法写入，这里不拦登记表自身。
        """
        registry = self._frozen_register(root)
        if not registry:
            return ()
        staged = [
            p for p in self._git(root, "diff", "--cached", "--name-only", "-z").split("\0")
            if p
        ]
        violations: list[tuple[str, str]] = []
        for rel in staged:
            expected = registry.get(rel)
            if expected is None:
                continue
            candidate = root / rel
            try:
                actual = hashlib.sha256(candidate.read_bytes()).hexdigest()
            except OSError:
                actual = None          # 文件被删了也算改动
            if actual == expected:
                continue
            head_bytes = self._git_blob_bytes(root, f"HEAD:{rel}")
            head_sha = (
                hashlib.sha256(head_bytes).hexdigest() if head_bytes is not None else None
            )
            if head_sha == expected:
                self._git(root, "checkout", "HEAD", "--", rel)
                violations.append((rel, "restored"))
            else:
                self._git(root, "reset", "--", rel)
                violations.append((rel, "refused"))
        return tuple(violations)

    def _root_delivery_blob(self, root: Path, name: str, expected_digest: str | None) -> tuple[str, str] | None:
        """Stage the bytes the file tool delivered, even if the user edits the worktree concurrently."""
        if not expected_digest:
            return None
        target = root / name
        open_input = harness_module("shared.lib.filesystem").open_regular_input
        with os.fdopen(open_input(target), "rb") as stream:
            mode = "100755" if os.fstat(stream.fileno()).st_mode & 0o100 else "100644"
            data = stream.read(settings.project_git_max_blob_bytes + 1)
        if len(data) > settings.project_git_max_blob_bytes or hashlib.sha256(data).hexdigest() != expected_digest:
            return None
        if self._secret_like(data[:1_000_000]):
            return None
        blob = self._git_binary(root, "hash-object", "-w", f"--path={name}", "--stdin", data=data)
        blob.check_returncode()
        return mode, blob.stdout.decode("ascii").strip()

    def _git_binary(self, cwd: Path, *args: str, data: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run([self.git, *args], cwd=cwd, input=data, capture_output=True, timeout=60, check=False)

    def _git_blob_bytes(self, cwd: Path, spec: str) -> bytes | None:
        """Read the exact blob bytes without decoding them as Git command output."""
        try:
            result = self._git_binary(cwd, "cat-file", "-p", spec)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return result.stdout if result.returncode == 0 else None

    def commit_main_files(
        self,
        *,
        project_id: str,
        expected_main_commit: str,
        files: dict[str, str],
        message: str,
        operation_id: str,
        actor_id: str,
        allowed_roots: frozenset[str] = frozenset(
            {"project.yaml", "PROJECT.md", "MEMORY.md", "access", "resources", "sources",
             ".research"}
        ),
    ) -> str:
        """Commit an authorized Project metadata projection directly to main."""
        if not files:
            raise ProjectRepositoryError("Cannot commit an empty Project metadata update")
        repo = self.project_path(project_id)
        safe_files = {
            self._safe_relative_path(relative): content for relative, content in files.items()
        }
        if any(PurePosixPath(path).parts[0] not in allowed_roots for path in safe_files):
            raise ProjectRepositoryError("Project metadata update escaped governed roots")
        with self._project_lock(project_id):
            self._configure_identity(repo)
            existing = self._git(
                repo,
                "log",
                DEFAULT_BRANCH,
                "--format=%H",
                "--grep",
                f"^Operation-ID: {operation_id}$",
                "-n",
                "1",
                check=False,
            )
            if existing:
                return existing.splitlines()[0]
            head = self._git(repo, "rev-parse", DEFAULT_BRANCH)
            if head != expected_main_commit:
                foreign = self._commits_not_made_by_platform(
                    repo, expected=expected_main_commit, current=head, session_id=""
                )
                if foreign:
                    raise ProjectRepositoryError("Project Git head changed during metadata update")
            import tempfile

            blobs: dict[str, str] = {}
            with tempfile.TemporaryDirectory(prefix="project-governance-") as directory:
                index_env = {"GIT_INDEX_FILE": str(Path(directory) / "index")}
                self._git(repo, "read-tree", head, env=index_env)
                for relative, content in safe_files.items():
                    blob = self._git_binary(
                        repo, "hash-object", "-w", "--stdin", data=content.encode("utf-8")
                    )
                    if blob.returncode:
                        raise ProjectRepositoryError("Could not store project metadata blob")
                    oid = blob.stdout.decode("ascii").strip()
                    blobs[relative] = oid
                    self._git(
                        repo,
                        "update-index",
                        "--add",
                        "--cacheinfo",
                        f"100644,{oid},{relative}",
                        env=index_env,
                    )
                tree = self._git(repo, "write-tree", env=index_env)
            current_tree = self._git(repo, "rev-parse", f"{head}^{{tree}}")
            if tree == current_tree:
                return head
            trailers = (
                f"Operation-ID: {operation_id}\n"
                f"Actor-ID: {actor_id}\n"
                "Workspace-ID: primary"
            )
            new_commit = self._git(
                repo,
                "commit-tree",
                tree,
                "-p",
                head,
                "-m",
                message[:500],
                "-m",
                trailers,
            )
            self._git(repo, "update-ref", f"refs/heads/{DEFAULT_BRANCH}", new_commit, head)
            symbolic_head = self._git(repo, "symbolic-ref", "-q", "HEAD", check=False)
            if symbolic_head == f"refs/heads/{DEFAULT_BRANCH}":
                for relative, content in safe_files.items():
                    self._write(repo, relative, content)
                    oid = blobs[relative]
                    self._git(
                        repo,
                        "update-index",
                        "--add",
                        "--cacheinfo",
                        f"100644,{oid},{relative}",
                    )
            return new_commit

    def publish_linear(
        self,
        *,
        project_id: str,
        session_id: str,
        expected_main_commit: str,
        paths: list[str],
        message: str,
        change_set_id: str,
        actor_id: str,
        expected_session_commit: str | None = None,
    ) -> str:
        """Replay approved Session paths onto main and create one linear commit."""
        self._require_conversation_workspace(project_id, session_id)
        repo = self.project_path(project_id)
        workspace = self.session_status(project_id, session_id)
        source = Path(workspace.path)
        if expected_session_commit and expected_session_commit != workspace.head_commit:
            raise ProjectRepositoryError("Session Git head changed; refresh before publishing")
        safe_paths = [self._safe_relative_path(path) for path in paths]
        if not safe_paths:
            raise ProjectRepositoryError("Cannot publish an empty path set")
        catalogue = self.workspace_catalogue(project_id)
        with self._project_lock(project_id), catalogue.quiescent(workspace.workspace_id):
            existing = self.commit_with_trailer(project_id, "Change-Set-ID", change_set_id)
            if existing:
                return existing
            head = self._git(repo, "rev-parse", DEFAULT_BRANCH)
            if head != expected_main_commit:
                raise ProjectRepositoryError("Project Git head changed; refresh before publishing")
            if source.resolve() == repo.resolve():
                # Research checkpoints already advance current project work.
                # Publication is a separate durable marker, never a replay of
                # one conversation's files over another conversation's work.
                from app.services.research_workspaces import PUBLISHED_REF
                return self._mark_publication(repo, PUBLISHED_REF, workspace.base_commit, safe_paths,
                    message, f"Workspace-ID: primary\nSession-ID: {session_id}\n"
                    f"Change-Set-ID: {change_set_id}\nActor-ID: {actor_id}")
            conflicts = (set(safe_paths) & set(self.paths_changed_on_main_since(project_id, session_id))
                         & set(self.paths_differing_from_main(project_id, session_id)))
            conflicts.discard(self._LEDGER_RELATIVE)
            if conflicts:
                raise ProjectRepositoryError("Resolve research workspace conflicts before adoption: " + ", ".join(sorted(conflicts)))
            # Primary writers cannot race the short candidate adoption.
            with catalogue.quiescent("primary"):
                if self._worktree_has_blocking_changes(repo):
                    raise ProjectRepositoryError("Checkpoint current research before adopting branch files")
                before = self._git(repo, "rev-parse", "HEAD")
                rollback_paths = list(dict.fromkeys([*safe_paths, self._LEDGER_RELATIVE,
                    f".research/orchestration/sessions/{session_id}.yaml"]))
                tracked = set(filter(None, self._git(repo, "ls-tree", "-r", "--name-only", "-z", before).split("\0")))
                try:
                    self._stage_and_commit_change_set(
                        repo=repo, source=source, safe_paths=safe_paths, session_id=session_id,
                        change_set_id=change_set_id, actor_id=actor_id, message=message, workspace=workspace)
                except BaseException:
                    if self._git(repo, "rev-parse", "HEAD") == before:
                        for path in rollback_paths:
                            if path in tracked:
                                self._git(repo, "--literal-pathspecs", "restore", f"--source={before}", "--staged", "--worktree", "--", path)
                            else:
                                self._git(repo, "--literal-pathspecs", "rm", "--cached", "--ignore-unmatch", "--", path, check=False)
                                candidate = repo / path
                                if candidate.is_file() or candidate.is_symlink():
                                    candidate.unlink()
                    raise
                from app.services.research_workspaces import PUBLISHED_REF
                published = self._mark_publication(repo, PUBLISHED_REF,
                    self._git(repo, "rev-parse", PUBLISHED_REF), safe_paths, message,
                    f"Workspace-ID: primary\nSession-ID: {session_id}\nChange-Set-ID: {change_set_id}\nActor-ID: {actor_id}")
                self._mark_publication(source, f"refs/research/workspaces/{workspace.workspace_id}/published",
                    workspace.base_commit, safe_paths, message, f"Workspace-ID: {workspace.workspace_id}\nPublished-In: {published}", advance_head=False)
                return published


    def _mark_publication(self, root: Path, reference: str, base: str, paths: list[str],
                          message: str, trailers: str, *, advance_head: bool = True) -> str:
        """Publish exactly reviewed paths, retaining every other draft in HEAD.

        The reviewed tree has its own Git ref. A merge marker links it into
        research history without checking out or overwriting working files.
        """
        import tempfile
        self._configure_identity(root)
        trailers += "\nResearch-Publication: true"
        head = self._git(root, "rev-parse", "HEAD")
        with tempfile.TemporaryDirectory(prefix="research-publication-") as directory:
            env = {"GIT_INDEX_FILE": str(Path(directory) / "index")}
            self._git(root, "read-tree", base, env=env)
            tracked = set(filter(None, self._git(root, "ls-tree", "-r", "--name-only", "-z", base).split("\0")))
            accepted = set(filter(None, self._git(root, "ls-tree", "-r", "--name-only", "-z", head).split("\0")))
            meaningful = [path for path in paths if path in accepted or path in tracked]
            for chunk in _chunk_paths_for_argv(meaningful):
                self._git(root, "--literal-pathspecs", "restore", f"--source={head}", "--staged", "--", *chunk, env=env)
            # Native bodies and their selected identities are one reviewed
            # result. Unselected draft rows never enter the publication tree.
            from app.services.harness_contract import ledger_module
            ledger = ledger_module()
            baseline_rows = self._native_record_rows_at(root, base)
            accepted_rows = self._native_record_rows_at(root, head)
            if baseline_rows or accepted_rows:
                scratch = Path(directory) / "records"
                store = ledger.RecordStore(scratch, scratch / "records.jsonl")
                store.carry(baseline_rows)
                baseline_heads = store.heads(include_retired=True)
                accepted_heads = store.heads(include_retired=True, rows=accepted_rows)
                selected = {identity for identity, item in accepted_heads.items()
                    if self._record_signature(item) != self._record_signature(baseline_heads.get(identity))
                    and (item.path in paths or self._LEDGER_RELATIVE in paths)}
                store.carry([row for row in accepted_rows if row.get("id") in selected],
                            published_from_commit=head)
                if store.ledger_path.is_file():
                    blob = self._git_binary(root, "hash-object", "-w", "--stdin", data=store.ledger_path.read_bytes())
                    if blob.returncode:
                        raise ProjectRepositoryError("Could not store reviewed native evidence")
                    oid = blob.stdout.decode().strip()
                    self._git(root, "update-index", "--add", "--cacheinfo", f"100644,{oid},{self._LEDGER_RELATIVE}", env=env)
            tree = self._git(root, "write-tree", env=env)
        reviewed = self._git(root, "commit-tree", tree, "-p", base, "-m", message,
                             "-m", trailers)
        if not advance_head:
            self._git(root, "update-ref", reference, reviewed)
            return reviewed
        current_tree = self._git(root, "rev-parse", "HEAD^{tree}")
        # If all draft files are reviewed, one ordinary marker is sufficient.
        if tree == current_tree:
            marker = self._git(root, "commit-tree", current_tree, "-p", head, "-m", message, "-m", trailers)
            self._git(root, "update-ref", "HEAD", marker, head)
            self._git(root, "update-ref", reference, marker)
        else:
            marker = self._git(root, "commit-tree", current_tree, "-p", head, "-p", reviewed,
                               "-m", message, "-m", trailers)
            self._git(root, "update-ref", "HEAD", marker, head)
            self._git(root, "update-ref", reference, reviewed)
        return marker


    def _stage_and_commit_change_set(
        self,
        *,
        repo: Path,
        source: Path,
        safe_paths: list[str],
        session_id: str,
        change_set_id: str,
        actor_id: str,
        message: str,
        workspace: Any,
    ) -> str:
        # Only exact selected file objects are replayed. An absent path on both
        # trees is a no-op; a path absent in the accepted tree is a deletion.
        # Git restore preserves executable/symlink mode without following a live
        # Session symlink, and literal pathspecs keep names such as [1] literal.
        touched: list[str] = []
        session_manifest = f".research/orchestration/sessions/{session_id}.yaml"
        selected = list(dict.fromkeys([*[p for p in safe_paths if p != self._LEDGER_RELATIVE], session_manifest]))
        trees: dict[str, dict[str, str]] = {}
        for revision in (workspace.head_commit, "HEAD"):
            entries: dict[str, str] = {}
            for chunk in _chunk_paths_for_argv(selected):
                listing = self._git(
                    repo, "--literal-pathspecs", "ls-tree", "-z", revision, "--", *chunk,
                )
                for entry in listing.split("\0"):
                    metadata, separator, relative = entry.partition("\t")
                    if separator:
                        entries[relative] = metadata
            trees[revision] = entries
        for relative in selected:
            metadata = trees[workspace.head_commit].get(relative)
            if metadata is None:
                # The Session manifest is auxiliary, not an implicit deletion.
                if relative == session_manifest:
                    continue
                metadata = trees["HEAD"].get(relative)
                if metadata is None:
                    continue
            if metadata.split()[:2] not in (
                ["100644", "blob"], ["100755", "blob"], ["120000", "blob"],
            ):
                raise ProjectRepositoryError(f"Cannot publish a non-file Git path: {relative}")
            touched.append(relative)
        for chunk in _chunk_paths_for_argv(touched):
            self._git(
                repo, "--literal-pathspecs", "restore", f"--source={workspace.head_commit}",
                "--staged", "--worktree", "--", *chunk,
            )
        self._carry_published_records(repo=repo, workspace=workspace, session_id=session_id,
                                      selected_paths=set(safe_paths))
        if not self._git(repo, "diff", "--cached", "--name-only"):
            return self._git(repo, "rev-parse", "HEAD")
        self._git(
            repo,
            "commit",
            "-m",
            message[:500],
            "-m",
            f"Change-Set-ID: {change_set_id}\nSession-ID: {session_id}\n"
            f"Session-Source-Commit: {workspace.head_commit}\nActor-ID: {actor_id}",
        )
        published_commit = self._git(repo, "rev-parse", "HEAD")
        audit_ref = f"refs/audit/sessions/{session_id}/{workspace.head_commit}"
        self._git(repo, "update-ref", audit_ref, workspace.head_commit)
        _materials = _materials_if_available()
        if _materials is not None:
            _materials.materialize(repo)
        return published_commit

    def _native_record_rows_at(self, repo: Path, revision: str) -> list[dict]:
        blob = self._git_blob_bytes(repo, f"{revision}:{self._LEDGER_RELATIVE}")
        if blob is None:
            return []
        try:
            rows = [json.loads(line) for line in blob.decode('utf-8').splitlines() if line.strip()]
            if not all(isinstance(row, dict) for row in rows):
                raise ValueError('ledger rows must be objects')
            return rows
        except (ValueError, UnicodeDecodeError) as exc:
            raise ProjectRepositoryError('The accepted native record ledger is unreadable') from exc

    @staticmethod
    def _record_signature(head) -> dict | None:
        if head is None:
            return None
        value = asdict(head)
        value.pop('saves', None)  # transport stamps do not alter a native head
        return value

    def _carry_published_records(self, *, repo: Path, workspace, session_id: str,
                                 selected_paths: set[str]) -> None:
        """Merge actual accepted native histories, never infer identity from files.

        Independent Sessions may append to their ledger without creating a
        shared-log merge ceremony. Only selected bodies or changed metadata on
        the exact same body are carried. Concurrent edits of one identity remain
        real conflicts; unrelated records retain their producers and versions.
        """
        rows = self._native_record_rows_at(repo, workspace.head_commit)
        if not rows:
            return
        ledger = ledger_module()
        target = ledger.workspace_store(repo)
        source = target.heads(include_retired=True, rows=rows)
        base_revision = self._git(repo, 'merge-base', 'HEAD', workspace.head_commit)
        baseline = target.heads(include_retired=True, rows=self._native_record_rows_at(repo, base_revision))
        current = target.heads(include_retired=True)
        publication = self._published_session_source(repo, session_id, workspace.head_commit,
                                                     self._git(repo, 'rev-parse', 'HEAD'))
        if publication:
            prior_source, prior_publication = publication
            prior = target.heads(include_retired=True, rows=self._native_record_rows_at(repo, prior_source))
            incorporated = target.heads(include_retired=True, rows=self._native_record_rows_at(repo, prior_publication))
            for identity, head in prior.items():
                if self._record_signature(head) == self._record_signature(incorporated.get(identity)):
                    baseline[identity] = head
        carry = set()
        for identity, head in source.items():
            before = self._record_signature(baseline.get(identity))
            accepted = self._record_signature(head)
            if accepted == before:
                continue
            if head.path not in selected_paths and self._LEDGER_RELATIVE not in selected_paths:
                continue
            existing = self._record_signature(current.get(identity))
            if existing == accepted:
                continue
            if existing != before:
                raise ProjectRepositoryError(f'Concurrent native record changes for {identity} ({head.path}); preserve both versions and resolve this actual record conflict')
            path = repo / self._safe_relative_path(head.path)
            if head.retired and not path.exists():
                carry.add(identity)
            elif (path.is_file() and not path.is_symlink()
                  and ledger.sha256_text(path.read_text(encoding='utf-8')) == head.sha256):
                carry.add(identity)
            elif head.path in selected_paths:
                raise ProjectRepositoryError(f'Native record bytes do not match the accepted identity: {head.path}')
        if not carry:
            return
        selected_rows = [row for row in rows if row.get("id") in carry]
        history_paths = []
        for row in selected_rows:
            digest = row.get("study_blob")
            if not digest:
                continue
            path = ledger.study_blob_path(digest)
            body = self._git_blob_bytes(repo, f"{workspace.head_commit}:{path}")
            if body is None or digest != row.get("sha256") or hashlib.sha256(body).hexdigest() != digest:
                raise ProjectRepositoryError(f"Accepted study history bytes cannot be verified: {path}")
            output = repo / path
            if not output.resolve().is_relative_to(repo.resolve()):
                raise ProjectRepositoryError("Study history path escapes project")
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(body)
            history_paths.append(path)
        for chunk in _chunk_paths_for_argv(history_paths):
            self._git(repo, "add", "--", *chunk)
        target.carry(selected_rows,
                     published_from_commit=workspace.head_commit)
        self._git(repo, 'add', '--', self._LEDGER_RELATIVE)

    # ── 用户交来的文件（材料）────────────────────────────────────────────
    #
    # 落点、字节池、指针三件事全在 `core.materials` —— 平台与 CLI 共用一份，
    # 不在这里再实现一遍。本层只做一件平台独有的事：**提交**。
    #
    # 落在**会话分支**上，不再直接 commit canonical main。理由是那条老路留下
    # 的缺口：材料在 main 上，已存在的会话分支早就分出去了，于是"用户在会话里
    # 传了文件、这个会话的 agent 永远读不到"。跨会话复用走 publish —— 和其它
    # 任何改动同一条路，没有第二套账。

    def stage_material(self, project_id, session_id, *, filename, stream, uploaded_by, note, max_bytes):
        """Keep a content-addressed original until the input owns a research destination."""
        from app.services.research_workspaces import _atomic_json

        catalogue = self.workspace_catalogue(project_id)
        materials = materials_module()
        ref = materials.stage(catalogue.root, filename, stream, uploaded_by=uploaded_by,
                              note=note, max_bytes=max_bytes)
        with self._project_lock(project_id):
            data = catalogue.read()
            pending = data["automatic"][session_id].setdefault("uploads", {})
            # Byte storage can deduplicate. Submission ownership must distinguish
            # even identical uploads in two browser tabs or by two collaborators.
            upload_id = secrets.token_hex(12)
            pending[upload_id] = dict(ref.as_ref_document(), id=upload_id, name=ref.name)
            _atomic_json(catalogue.path, data)
        return ref, upload_id

    def prepare_staged(self, data, session_id, target_id, selection):
        """Validate destination names, ownership and immutable source receipts under the lock."""
        materials = materials_module()
        root = Path(data["workspaces"][target_id]["path"])
        pending = data["automatic"][session_id].get("uploads", {})
        ids = set(selection["uploads"])
        aliases = selection.get("upload_aliases") or {}
        inputs = {r["id"]: (r.get("name", k), r) for k, r in pending.items() if r["id"] in ids}
        if (len(ids) != len(selection["uploads"]) or ids != inputs.keys()
                or any(r["uploaded_by"] != selection["actor_id"] for _, r in inputs.values())
                or not isinstance(aliases, dict) or not aliases.keys() <= ids):
            raise materials.MaterialError("暂存附件已变更，请重新选择。",
                                          en="Staged uploads changed before selection.")
        batch = {}

        def include(name, receipt):
            # Never canonicalize a generated path into a different filename, or
            # treat glob syntax in a proposed alias as a Git pathspec.
            if (not isinstance(name, str) or materials.safe_name(name) != name
                    or any(c in name for c in "\0\n\r*?[")
                    or name.casefold().endswith(materials.REF_SUFFIX)):
                raise materials.MaterialError("请指定不含路径或通配符的材料文件名。",
                                              en="Use a plain filename without paths or wildcards.")
            if name in batch and batch[name]["sha256"] != receipt["sha256"]:
                raise materials.MaterialNameConflictError(
                    f"同名材料 {name} 内容不一致。", en=f"Conflicting materials named {name}.")
            batch.setdefault(name, receipt)

        for key, (name, receipt) in inputs.items():
            include(aliases.get(key, name), receipt)
        sources = {}
        for item in selection["reused"]:
            name, source_id, digest = item[:3]
            destination = item[3] if len(item) == 4 and item[3] is not None else name
            source = data["workspaces"].get(source_id)
            if source and not source.get("unavailable") and source_id not in sources:
                path = Path(source["path"])
                sources[source_id] = {r.name: r for r in materials.inventory(path) if r.present}
            ref = sources.get(source_id, {}).get(name)
            if ref is None or ref.sha256 != digest:
                raise materials.MaterialError("源研究材料已变更，请重新选择。",
                                              en="Source material changed before selection.")
            try:
                path = Path(source["path"])
                materials.verified_upload(path, materials.pool_root(path), ref)
            except ValueError as exc:
                raise materials.MaterialError("源研究材料无法核验。",
                                              en="Cannot verify source material.") from exc
            include(destination, {"sha256": digest, "uploaded_by": selection["actor_id"],
                                  "note": f"From {source_id}: {name}"})
        if not batch:
            return {}
        existing = {ref.name: ref for ref in materials.inventory(root)}
        directory = root / materials.MATERIALS_RELATIVE
        prepared = {}
        for name, receipt in batch.items():
            target = directory / name
            pointer = directory / (name + materials.REF_SUFFIX)
            old = existing.get(name)
            if (target.resolve() != target or pointer.resolve() != pointer
                    or ((target.exists() or pointer.exists() or old)
                        and (old is None or old.sha256 != receipt["sha256"]))):
                raise materials.MaterialNameConflictError(
                    f"目标研究已有不同内容的 {name}，未覆盖。",
                    en=f"Target already contains a different {name}.")
            if old:
                try:
                    materials.verified_upload(root, materials.pool_root(root), old)
                except ValueError as exc:
                    raise materials.MaterialError(
                        "目标材料已变更，未覆盖。",
                        en="Target material was modified. Not overwritten.",
                    ) from exc
                continue
            prepared[name] = (receipt, materials.staged_original(root, receipt["sha256"]))
        return prepared

    @contextmanager
    def attach_staged(self, data, session_id, target_id, selection):
        """Publish the batch and binding together. Only roll back this command's new files."""
        materials = materials_module()
        root = Path(data["workspaces"][target_id]["path"])
        materials.materialize(root)
        prepared = self.prepare_staged(data, session_id, target_id, selection)
        pending = data["automatic"][session_id].get("uploads", {})
        for key, ref in list(pending.items()):
            if ref["id"] in selection["uploads"]:
                del pending[key]
        if not prepared:
            yield
            return
        directory = root / materials.MATERIALS_RELATIVE
        ignore = directory / ".gitignore"
        tracked = [ignore, *(directory / (n + materials.REF_SUFFIX) for n in prepared)]
        paths = [p.relative_to(root).as_posix() for p in tracked]
        if ignore.is_symlink() or self._git(root, "status", "--porcelain", "--", *paths):
            raise materials.MaterialError("目标材料指针有未提交的更改，未覆盖。",
                                          en="Uncommitted material receipts. Not overwritten.")
        original_ignore = ignore.read_bytes() if ignore.is_file() else None
        head = self._git(root, "rev-parse", "HEAD")
        committed = None
        created = []
        try:
            for name, (receipt, original) in prepared.items():
                target = directory / name
                # File systems can consider two spellings equivalent.
                if target.exists():
                    raise materials.MaterialNameConflictError(
                        f"材料名冲突：{name}。", en=f"Conflicting material name: {name}.")
                created.append((target, receipt["sha256"]))
                materials.place(root, name, original, uploaded_by=receipt["uploaded_by"],
                                uploaded_at=receipt.get("uploaded_at"), note=receipt["note"])
            committed = self._commit_platform_write(
                root, session_id=session_id, actor_id=selection["actor_id"],
                paths=paths, subject="materials: attach research inputs")
            yield
        except Exception:
            # Never rewind an intervening revision or reset unrelated staged files.
            if committed and self._git(root, "rev-parse", f"{committed}^") == head:
                self._git(root, "update-ref", "HEAD", head, committed)
            if self._git(root, "rev-parse", "HEAD") == head:
                self._git(root, "reset", "-q", head, "--", *paths)
                for path, digest in created:
                    if path.is_file() and path.resolve() == path:
                        with path.open("rb") as stream:
                            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                                continue
                        path.unlink()
                    pointer = path.with_name(path.name + materials.REF_SUFFIX)
                    if pointer.is_file() and pointer.resolve() == pointer:
                        try:
                            doc = json.loads(pointer.read_bytes())
                        except (ValueError, OSError):
                            continue
                        if isinstance(doc, dict) and doc.get("sha256") == digest:
                            pointer.unlink()
                if original_ignore is None:
                    ignore.unlink(missing_ok=True)
                elif ignore.is_file() and ignore.resolve() == ignore:
                    ignore.write_bytes(original_ignore)
            raise

    def add_session_material(
        self,
        project_id: str,
        session_id: str,
        *,
        filename: str,
        stream: IO[bytes],
        uploaded_by: str,
        note: str = "",
        source: str = "upload",
        max_bytes: int | None = None,
    ) -> tuple[Any, str | None]:
        """把一份用户文件放进会话工作区并提交指针。返回 (材料, commit sha)。

        commit sha 为 None = 幂等命中（同名同内容重传），没有产生新提交。
        """
        # 这一步是本职工作，取不到模块就硬失败 —— 默默不做等于回执说"存好了"
        # 而盘上什么都没有。
        self._require_conversation_workspace(project_id, session_id)
        materials = materials_module()
        workspace = self.session_status(project_id, session_id)
        root = Path(workspace.path)
        with self._project_lock(project_id):
            reference, paths = materials.place(
                root,
                filename,
                stream,
                uploaded_by=uploaded_by,
                note=note,
                material_source=source,
                max_bytes=max_bytes,
            )
            commit = self._commit_platform_write(
                root,
                session_id=session_id,
                actor_id=uploaded_by,
                paths=paths,
                subject=f"materials: add {reference.name}",
                trailers=(
                    f"Material-SHA256: {reference.sha256}",
                    f"Material-Bytes: {reference.size_bytes}",
                ),
            )
        return reference, commit

    def _commit_platform_write(
        self,
        root: Path,
        *,
        session_id: str,
        actor_id: str,
        paths: Sequence[str],
        subject: str,
        trailers: Sequence[str] = (),
    ) -> str | None:
        """平台自己在会话分支上提交若干路径。返回 commit sha，无改动时 None。

        `Session-ID` 与平台提交者身份是 `_commits_not_made_by_platform` 的判据
        —— 没有它们，下一次 checkpoint 会把这条提交判成越权并让整个 turn 失败。
        所以提交形状只能有一处，别在第四个地方手抄一份。

        提交用 pathspec 限定：工作树里别人未提交的改动一个都不会被顺手带走。
        """
        safe = [self._safe_relative_path(value) for value in paths]
        if not safe:
            return None
        self._git(root, "add", "--", *safe)
        if not self._git(root, "diff", "--cached", "--name-only", "--", *safe):
            return None
        body = "\n".join([f"Session-ID: {session_id}", f"Actor-ID: {actor_id}", *trailers])
        self._git(root, "commit", "-m", subject, "-m", body, "--", *safe)
        return self._git(root, "rev-parse", "HEAD")

    @staticmethod
    def content_hash(content: str) -> str:
        return hashlib.sha256(content.encode()).hexdigest()


def get_project_repository() -> GitProjectRepository:
    """Resolve configured roots at call time (important for tests and tenants)."""
    return GitProjectRepository()
