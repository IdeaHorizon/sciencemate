"""基于 JSON 文件的 artifact + memory 存储。

它替代完整平台里用 Postgres 做的事情。单次 run 的 state 放在
output/{run_id}/ 下。owner 可以直接 `cat` JSON 文件来检查。

目录结构：
  output/{run_id}/
    artifacts/{type}__{slug}.json     —— 每个保存的 artifact 一个文件
    memory.jsonl                       —— 仅追加的 memory 日志
    transcript.jsonl                   —— 仅追加的 LLM / 工具调用日志
    summary.json                       —— 最终 run 结果（status、outputs、…）
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core import artifact_provenance as _provenance
from core import transcript_notifications
from core.cancellation import Execution
from core.paths import org_root as _paths_org_root
from core.paths import project_dir as _paths_project_dir
from core.paths import research_scope, run_in_scope
from core.tool_errors import ToolRejection
from shared.lib import filelock

if TYPE_CHECKING:
    from core.ledger import Head, RecordStore


def _project_root(project_id: str | None) -> Path | None:
    """`core.paths.project_dir` + **机械建目录**：项目根与 `workspace/`。

    不是纯转发 —— `State.new` / `reopen` 靠它保证项目目录存在。
    """
    p = _paths_project_dir(project_id)
    if p is not None:
        p.mkdir(parents=True, exist_ok=True)
        # v3.8：项目级工作区**机械创建**。E2E-3 之前它只是 experiment
        # harness.yaml 提示词里的一句约定 —— 目录从来没被建过，于是实验节点
        # 只能去共享的 <平台>/workspace/tau-bench/ 干活，并在那里读到了 32
        # 小时前另一个项目留下的 trajectory 日志。约定不该是提示词。
        (p / "workspace").mkdir(exist_ok=True)
    return p


def _org_root() -> Path:
    """thin wrapper over `core.paths.org_root`。"""
    p = _paths_org_root()
    p.mkdir(parents=True, exist_ok=True)
    return p


# ── v2.1 entity scope 表 ────────────────────────────────────────────────────
# 哪些 entity 默认存在 org 层（跨项目共享）；其它默认项目层
# 注：skill 不在 KB 里（独立系统，folder + SKILL.md），不放这里

# Legacy internal import compatibility only. Health is checked per scope on reads/writes;
# this dictionary no longer authorizes bypassing index freshness checks.
_SEMANTIC_INDEX_INITIALIZED: dict[str, bool] = {}


def _slug(s: str, max_len: int = 60) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", s).strip("-")
    return (s or "x")[:max_len]


def apply_env_tokens_limit(state: "State") -> None:
    """给顶层 state 设 `HARNESS_TOKENS_LIMIT`（>0 时激活 agent_loop 的 v3.1
    熔断：1× 警告、1.5× 硬停）。默认 0=无限。

    v3.2 修复：`State.new()` 一直会读这个 env var，但顶层 orchestrator state
    在 chat.py/run_e2e_dogfood.py 里是**直接调 `State(...)` 构造函数**（走
    `_make_or_load_orchestrator_state`），完全绕开 `State.new()` —— 导致
    orchestrator 自己的 `tokens_limit` 永远是 dataclass 默认值 0（无限），
    子节点又从父节点继承这个 0，整条链路的熔断从未真正激活过
    （v8/v9 dogfood 实测：experiment 烧到 2.36M tokens 都没触发 1.5×900k 硬停）。
    两处构造路径必须都调用本函数，不能只在 `State.new()` 里读一次。
    """
    tl = int(os.environ.get("HARNESS_TOKENS_LIMIT", "0") or 0)
    if tl > 0:
        state.tokens_limit = tl


def apply_env_runtime_capabilities(state: "State") -> None:
    """Compatibility wrapper for direct ``State(...)`` construction paths."""
    from core.runtime_capabilities import apply_env_runtime_capabilities as _apply

    _apply(state)


class StateContractError(ValueError, ToolRejection):
    """State 层**故意**的拒绝：非法取值、冻结产物、状态机不允许的转换。

    继承 ValueError 是为了不动任何 `except ValueError` 的调用方；继承
    ToolRejection 是为了让 dispatch 认得出"这是按设计说不"，而不是把它记成
    `tool_exception`（我们的代码崩了）。

    差别在界面上很大：本机库里 19 条"artifact 已冻结，请带 amendment_reason
    重发"被展示成 `ValueError: …`，读起来像平台出故障 —— 而它其实是预注册
    防篡改语义在正常工作，且那段话已经把下一步说得很清楚了。
    """


@dataclass
class State:
    """每次 run 的 state 目录。把它传给工具 + context_engine。

    持久化分层：
      - run-local（每次 run 一份）：artifacts/ / transcript.jsonl / summary.json
      - project-scoped（如果传 project_id）：memory.jsonl + kb_*.jsonl
        → 跨 run 共享，让 KB 跟 memory 在项目尺度上 **复利**
      - 没传 project_id 时，memory 和 KB 都退回 run-local（教学版默认）
    """
    run_id: str
    node_type: str
    root: Path
    project_id: str | None = None              # 项目 id（None = 不跨 run 持久化）
    project_root: Path | None = None           # 项目持久化目录（derived 自 project_id）
    tenant_id: str | None = None             # 平台运行身份；CLI/local 默认 None
    session_id: str | None = None            # 平台 Session；run-local 状态隔离键
    # App Server freezes these before dispatch. Containers are disposable
    # materializations; child states inherit this capability unchanged.
    research_deadline: dict | None = None  # App Server froze UTC times for this task.
    platform_attempt_id: str | None = None
    sandbox_manifest: dict[str, Any] | None = None
    sandbox_manifest_hash: str | None = None
    # Platform-owned Git worktree. Nodes only see a normal filesystem cwd;
    # observation/checkpoint authority stays in the framework and App Server.
    project_worktree: Path | None = None
    background_curation: bool = False
    workspace_root: Path | None = None
    workspace_relative_path: str | None = None
    # 节点在 Git 里的记录目录（= 它自己的节点目录）；由 bind_project_workspace 唯一决定。
    # None = 该节点没有 Git 内记录目录（作用域是单个文件，或没绑 worktree）→ 一切落 run 本地。
    workspace_records_dir: Path | None = None
    # ── 这一趟是**被谁、按哪份合同**派来的（#1080 第 4 条）─────────────────
    #
    # 从前 child State 里一个字段都没有：节点要判"我这趟在做哪件事"，只能去扫
    # "此刻项目里有几份 prereg"。续跑、接管、上游重派这三类跨 run 场景因此都
    # 没有可比较的身份 —— #1052 的翼型会话里，新任务落回了旧 child 的上下文。
    #
    # 四个字段一起进 `run_start` 事件，节点和审计读的是同一份。
    task_instance_uuid: str | None = None
    task_contract_revision: int | None = None
    task_contract_digest: str | None = None
    #: 父 run 里**那一次** run_node 调用的身份（每次派发一个，不复用）。
    parent_dispatch_id: str | None = None
    # Budget tracking（query_budget 工具读这些）
    tokens_used: int = 0                  # 累计 LLM token 消耗
    tokens_limit: int = 0                 # 0 = 无限制（开发阶段默认）；>0 = 软上限，query_budget 提醒
    tool_calls_made: int = 0              # 累计 tool 调用次数
    # read-before-edit 安全约束（read_file / write_file / edit_file 用）
    files_read: set[str] = field(default_factory=set)   # 本次 run 已经 read 过的绝对路径
    # Hook 之间共享 / 跨 turn 保持的小状态（memory_delta / scratchpad 等都用它）
    hook_state: dict[str, Any] = field(default_factory=dict)
    # Process-owner capabilities.  Node inputs and LLM tool arguments cannot
    # mutate this trust boundary.
    runtime_capabilities: frozenset[str] = field(default_factory=frozenset)
    execution: Execution = field(default_factory=Execution, repr=False, compare=False)
    # 白板：run 内跨轮工作状态。**覆盖语义** —— 一块板子，不是一本日志。
    # 语义、容量、渲染全在 core/whiteboard.py（唯一真相源）。
    # 类型从 list[str] 改成 str（2026-08-13）：旧的追加日志涨到 639 条 / 50KB，
    # 每轮全量注入把上下文挤爆，模型连着 591 轮只写笔记不干活。
    scratchpad: str = ""
    scratchpad_revision: int = 0        # 改写次数（进展熔断读它）
    scratchpad_revised_turn: int = 0    # 上次改写发生在第几轮（注入时算年龄）
    # subagent / 递归调度（depth=0 表示 top-level；>0 表示被 run_node 工具调起的子节点）
    depth: int = 0
    sub_run_id: str | None = None          # 父分配的子 run 标签（人类可读）
    parent_run_id: str | None = None       # 父 run_id（用于 transcript 链）

    def __post_init__(self) -> None:
        from core.naming import canonical_node_type

        self.node_type = canonical_node_type(self.node_type)
        # root 必须**生而绝对**（issue #426 nidy 现场，2026-08-13）。
        #
        # 相对的 root 不会在这里报错，而是毒化下游每一处路径计算，且毒发时
        # 报错指向假原因：CLI 用相对 `output/` 起 run → experiment 的
        # run-local 默认 run_root 算出来也是相对的 → `_normalize_path` 只认
        # `/`、`~` 开头，返回 None → 默认角色被**静默丢弃** → 这个 run 没有
        # 任何可写角色 → agent 给的（完全正确的）绝对 workdir 匹配不到东西 →
        # "must be inside a declared writable role" → submit_job 全拒 →
        # 与 safe_run_bash 长任务门互锁 → 6 连败 → 熔断锁死节点。
        # 第一环和最后一环隔着五层，中间没有一层报出真名。
        #
        # 修在 dataclass 自己身上而不是 State.new：chat.py 等处有绕过工厂的
        # 直接构造，堵工厂堵不住全部入口。
        self.root = Path(self.root).resolve(strict=False)

    @property
    def transcript_path(self) -> Path:
        return self.root / "transcript.jsonl"

    @property
    def summary_path(self) -> Path:
        return self.root / "summary.json"

    @classmethod
    def new(cls, node_type: str, base_dir: Path,
            project_id: str | None = None, *,
            tenant_id: str | None = None,
            session_id: str | None = None,
            project_worktree: Path | None = None,
            task_instance_uuid: str | None = None,
            task_contract_revision: int | None = None,
            task_contract_digest: str | None = None,
            parent_dispatch_id: str | None = None) -> State:
        run_id = f"{int(time.time())}-{uuid.uuid4().hex[:6]}"
        root = base_dir / run_id
        root.mkdir(parents=True)
        (root / "artifacts").mkdir()
        project_root = _project_root(project_id)
        inst = cls(
            run_id=run_id, node_type=node_type, root=root,
            tenant_id=tenant_id, project_id=project_id,
            session_id=session_id, project_root=project_root,
            task_instance_uuid=task_instance_uuid,
            task_contract_revision=task_contract_revision,
            task_contract_digest=task_contract_digest,
            parent_dispatch_id=parent_dispatch_id,
        )
        apply_env_tokens_limit(inst)
        apply_env_runtime_capabilities(inst)
        if project_worktree is not None:
            from core.project_workspace import bind_project_workspace

            bind_project_workspace(inst, project_worktree)
            # Created once, before the first event/checkpoint. The same session
            # may later run a different study in this very same runtime root.
            if scope := research_scope(inst):
                with (root / ".research-scope").open("x", encoding="ascii") as file:
                    file.write(scope)
        return inst

    @classmethod
    def reopen(cls, node_type: str, base_dir: Path, run_id: str,
               project_id: str | None = None, *,
               tenant_id: str | None = None,
               session_id: str | None = None,
               project_worktree: Path | None = None,
               task_instance_uuid: str | None = None,
               task_contract_revision: int | None = None,
               task_contract_digest: str | None = None,
               parent_dispatch_id: str | None = None) -> State:
        """重新打开一个**已存在**的 run 目录 —— 死亡续跑用。

        与 `new` 的唯一区别是 run_id 不新生成：transcript 继续追加、产物目录
        原地复用、checkpoint 就在旁边。一次被打断的 run 续跑之后仍然是**同一
        个 run**，而不是"又开了一个"（wangd 2026-08-18：「上一个 curator 被
        打断，然后就新开一个 curator，这非常离谱」）。
        """
        if Path(run_id).name != run_id or run_id in (".", ".."):
            raise ValueError("Invalid run_id for resume")
        root = base_dir / run_id
        if not root.is_dir():
            raise FileNotFoundError(f"run 目录不存在，无法续跑：{root}")
        project_root = _project_root(project_id)
        inst = cls(
            run_id=run_id, node_type=node_type, root=root,
            tenant_id=tenant_id, project_id=project_id,
            session_id=session_id, project_root=project_root,
            task_instance_uuid=task_instance_uuid,
            task_contract_revision=task_contract_revision,
            task_contract_digest=task_contract_digest,
            parent_dispatch_id=parent_dispatch_id,
        )
        inst.project_worktree = project_worktree
        if not run_in_scope(root, research_scope(inst)):
            raise ValueError("Run does not belong to this research workspace")
        (root / "artifacts").mkdir(exist_ok=True)
        apply_env_tokens_limit(inst)
        apply_env_runtime_capabilities(inst)
        if project_worktree is not None:
            from core.project_workspace import bind_project_workspace

            bind_project_workspace(inst, project_worktree)
        return inst

    # ── Artifacts ────────────────────────────────────────────────────────────
    # ── 研究记录：原生文件 + 账本（core/ledger，RFC 2026-09-12 §6）────────────
    #
    # 2026-09-12 之前每份产物是一个 JSON 信封落在 `<节点>/artifacts/`，冻结原地改写
    # 文件，旧版进 `.versions/`。现在正文就是文件（`plan/pre_registration__Q1.md`），
    # 框架事实进账本；冻结是账本上的一行，版本历史归 git。消费方拿到的 record
    # 形状不变（type / name / content / metadata / created_at / provenance /
    # produced_by_* / version / content_hash），只是没有人再需要拆信封。

    @property
    def memory_path(self) -> Path:
        """有 project_id 时项目级持久化，否则 run-local。"""
        if self.project_root:
            return self.project_root / "memory.jsonl"
        return self.root / "memory.jsonl"

    @property
    def records_dir(self) -> Path:
        """本节点的记录落在哪个目录：绑了 worktree 是它自己的节点目录，否则 run 本地。"""
        target = getattr(self, "workspace_records_dir", None)
        if target is not None:
            target = Path(target)
            target.mkdir(parents=True, exist_ok=True)
            return target
        target = self.root / "artifacts"
        target.mkdir(parents=True, exist_ok=True)
        return target

    def _run_store(self) -> "RecordStore":
        """run 本地账本：随 run 生灭。装运行时记录（run_local 类型）和没绑
        worktree 时的一切记录。"""
        from core.ledger import RecordStore

        return RecordStore(self.root / "artifacts", self.root / "records.jsonl",
                           snapshot_dir=self.root / "versions")

    def _worktree_store(self) -> "RecordStore | None":
        worktree = getattr(self, "project_worktree", None)
        if not worktree or getattr(self, "workspace_records_dir", None) is None:
            return None
        from core.ledger import workspace_store

        return workspace_store(worktree, snapshot_dir=Path(worktree) / ".research/runtime/record-versions")

    def _stores(self) -> "list[RecordStore]":
        """读的顺序：工作区账本在前（协作总线），run 本地在后。"""
        out = []
        worktree = self._worktree_store()
        if worktree is not None:
            out.append(worktree)
        out.append(self._run_store())
        return out

    def _store_for(self, artifact_type: str) -> "tuple[RecordStore, Path]":
        """这一类记录该进哪本账、落哪个目录。

        判据只问策略表一位（`artifact_policy.run_local`）：运行时记录（压缩摘要、
        资源画像…）进 run 本地账；其余进工作区账、落本节点目录。没绑 worktree
        （CLI / fixture）或文件作用域的节点（curator 只拥有 MEMORY.md）一律 run 本地。
        """
        from shared.lib.artifact_policy import is_run_local

        worktree = self._worktree_store()
        if worktree is None or is_run_local(artifact_type):
            return self._run_store(), self.root / "artifacts"
        return worktree, Path(self.workspace_records_dir)  # type: ignore[arg-type]

    def artifact_write_target(self, artifact_type: str, name: str, content: str,
                              *, body_format: str | None = None) -> tuple[str, Path]:
        """Resolve the save destination without writing or granting access."""
        from core.naming import canonical_artifact_name, canonical_artifact_type

        kind = canonical_artifact_type(artifact_type)
        artifact_id = f"{kind}__{_slug(canonical_artifact_name(kind, name))}"
        store, directory = self._store_for(kind)
        _, path = store.write_target(artifact_id=artifact_id, artifact_type=kind,
                                     content=content, directory=directory, body_format=body_format)
        return artifact_id, path

    def artifact_head(self, artifact_id: str) -> "Head | None":
        """账本上的当前状态（路径、版本、冻结…）；不读正文。"""
        for store in self._stores():
            head = store.head(artifact_id)
            if head is not None:
                return head
        return None

    from core.workspace_runtime import artifact_transaction

    @artifact_transaction
    def save_artifact(self, artifact_type: str, name: str, content: str,
                      metadata: dict | None = None,
                      provenance: dict | None = None,
                      amendment_reason: str | None = None,
                      _write_capability: object | None = None,
                      _body_format: str | None = None, plan_change: dict | None = None) -> dict:
        """provenance=None → 本 run 自己产的（默认，行为同以前）。

        转发/回填/导入的调用方**必须**传 —— 否则接收方会被记成产出方，
        外部导入的材料转发一次就被洗成平台自产。见 core/artifact_provenance。
        """
        if metadata is None:
            metadata = {}
        elif not isinstance(metadata, dict):
            raise TypeError("artifact metadata must be a dict or None")

        # Approval- and provenance-bearing artifacts are credentials, not
        # arbitrary documents.  Enforce lifecycle-tool ownership at the final
        # persistence boundary so internal callers cannot bypass it.
        from core.artifact_capabilities import validate_artifact_write
        from core.naming import canonical_artifact_name, canonical_artifact_type

        artifact_type = canonical_artifact_type(artifact_type)
        name = canonical_artifact_name(artifact_type, name)

        validate_artifact_write(
            node_type=self.node_type,
            artifact_type=artifact_type,
            capability=_write_capability,
            provenance=provenance,
            metadata=metadata,
        )

        # 可选数值核对记录实际观察。缺失、定位失败和不同值均披露，
        # 不成为保存许可，也不要求重跑已经完成的渲染。
        # 只核**本 run 新铸**的（provenance=None）：转发/导入是在搬一份既有记录，
        # 接收方 run 里未必读得到出处，那不是这份记录的矛盾。
        if (artifact_type == "figure" and provenance is None
                and metadata.get("record") == "rendered_figure"):
            from shared.lib.publication_figures import value_check_at_mint

            metadata = {**metadata, "annotated_values_check":
                        value_check_at_mint(metadata, self.read_artifact)}

        from core import ledger as _ledger

        if _body_format is not None and not _provenance.is_imported({"provenance": provenance}):
            raise ValueError("Explicit body format is only for host-imported source previews")
        artifact_id, body_target = self.artifact_write_target(
            artifact_type, name, content, body_format=_body_format)
        store, directory = self._store_for(artifact_type)
        existing = store.head(artifact_id)
        # Runtime records remain host-owned. Explicit read-only mount facts
        # still apply to their actual target, independently of quality/freeze.
        if isinstance(self.sandbox_manifest, dict):
            from core.sandbox import parse_manifest, _effective_mode
            mounts = [(Path(path), mode) for path, mode in parse_manifest(self.sandbox_manifest).mounts]
            protected_targets = [body_target]
            if existing is not None and _body_format is not None:
                protected_targets.append(store.abs_path(existing))
            if any(_effective_mode(mounts, target) == "ro" for target in protected_targets):
                raise PermissionError("Artifact body is inside an explicitly read-only path")
        if self.project_worktree is not None and body_target.is_relative_to(Path(self.project_worktree).resolve()):
            from core.side_effect_contract import promised_read_only, refuse_user_source_write
            refuse_user_source_write(promised_read_only(self), body_target.relative_to(Path(self.project_worktree).resolve()).as_posix())
        if existing is not None:
            artifact_id = existing.artifact_id
            from .artifact_delivery import SUBMISSION_FIELD
            if SUBMISSION_FIELD in existing.metadata and SUBMISSION_FIELD not in metadata:
                # A generic edit invalidates submission. Keep that fact even
                # when this identity has an older frozen version; omitting the
                # receipt must not revive the legacy delivery interpretation.
                metadata = {**metadata, SUBMISSION_FIELD: None}
        if existing is not None:
            # Frozen history does not grant another node's directory. Revision
            # intent/reason and actual write authority are independent facts.
            owner_dir = store.abs_path(existing).parent.resolve()
            if owner_dir != Path(directory).resolve():
                raise StateContractError(
                    f"artifact {artifact_id!r} 是别的节点的记录"
                    f"（{existing.produced_by_node_type or '?'} 写在 {existing.path}），"
                    f"本节点（{self.node_type}）不能覆盖别的节点目录里的记录。"
                    f"要在它基础上改：由产出方修订；冻结版修订会保留版本、差异与修订者；"
                    f"要另起一份自己的：换一个 name，它会落在本节点自己的目录里、"
                    f"盖本节点的章。"
                )
        amendment: dict | None = None
        preserved_provenance: dict | None = None
        if existing is not None and existing.frozen and existing.frozen_version == existing.version:
            reason = (amendment_reason or "").strip() or None
            old = store.record(artifact_id) or {}
            if _ledger.sha256_text(old.get("content") or "") != existing.sha256:
                old = next((r for r in store.versions(artifact_id) if r["version"] == existing.version), {})
                if _ledger.sha256_text(old.get("content") or "") != existing.sha256:
                    raise ValueError("Original pinned bytes are unavailable for an auditable amendment")
            diff = _ledger.compute_amendment_diff(old, content, metadata)
            # 修订**不是**产出：本 run 改了别人的证据，不等于本 run 产出了这份证据
            # （2026-09-01 实拍：一趟只修订上游账本的 run 把 experiment_log 的
            # produced_by_run_id 改写成自己，真做实验那趟名下归零）。修订者记在
            # amendment 里，产出方保留。
            preserved_provenance = existing.provenance or None
            amendment = {
                "from_version": existing.version,
                "reason": reason,
                "at": datetime.now(timezone.utc).isoformat(),
                "by_node_type": self.node_type,
                "by_run_id": self.run_id,
                "diff": diff,
            }
        # 产出方身份（issue #202）：调用方显式传的 > 修订时保留的原产出方 > 本 run。
        prov = (provenance if isinstance(provenance, dict)
                else preserved_provenance if preserved_provenance is not None
                else _provenance.produced(self.node_type, self.run_id))
        _by_node, _by_run = _provenance.true_producer({"provenance": prov})
        record = store.save(
            artifact_id=artifact_id, artifact_type=artifact_type, name=name,
            content=content, metadata=metadata, directory=directory,
            created_at=self._next_artifact_timestamp(), provenance=prov,
            produced_by_node_type=_by_node, produced_by_run_id=_by_run,
            by_node=self.node_type, by_run=self.run_id, amendment=amendment,
            body_format=_body_format, plan_change=plan_change,
        )
        if not record.get("reused"):
            if amendment:
                try:
                    self.append_transcript("artifact_amended", artifact_id=artifact_id,
                        from_version=amendment["from_version"], to_version=record["version"],
                        reason=(amendment["reason"] or "")[:300] or None,
                        changed_metadata_keys=amendment["diff"].get("changed_metadata_keys"),
                        content_changed=amendment["diff"].get("content_changed"))
                except OSError:
                    pass
            elif existing is not None:
                self.hook_state["_last_artifact_overwrite"] = {
                    "artifact_id": artifact_id, "version": int(record["version"]) - 1,
                    "at": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")}
        head = store.head(artifact_id)
        path = store.abs_path(head) if head is not None else directory / artifact_id
        result = {"id": artifact_id, "path": self._artifact_display_path(path),
                  "version": int(record.get("version") or 1)}
        if artifact_type == "manuscript" and record.get("reused"):
            result["reused"] = True
        if artifact_type == "research_plan":
            result.update(reused=bool(record.get("reused")), content_hash=record["content_hash"],
                          plan_revision=record["metadata"].get("plan_revision", {"kind": "unclassified"}))
        # Forwarded inputs and imports are never this assignment's output.
        projection = self.hook_state.get("_deliverable_projection")
        if provenance is None and projection and projection["artifact_type"] == artifact_type:
            result.update(self._publish_deliverable(
                projection, artifact_id, result["version"], content))
        return result

    def _publish_deliverable(
        self, projection: dict, artifact_id: str, version: int, content: str,
    ) -> dict:
        """The ledger already owns the version, even if publication fails."""
        from core.project_workspace import project_deliverable

        receipt = {**projection, "artifact_id": artifact_id, "version": version}
        self.hook_state["_deliverable_receipt"] = receipt
        if self.project_worktree is None:
            receipt.update(status="skipped", error="本次运行没有项目工作区")
            return {"deliverable_projection_skipped": receipt["error"]}
        try:
            path = project_deliverable(self, projection["path"], content, artifact_id=artifact_id)
        except (OSError, ValueError, RuntimeError) as exc:
            receipt.update(status="failed", error=f"{type(exc).__name__}: {exc}")
            self.append_transcript("deliverable_projection_failed", artifact=artifact_id,
                                   path=projection["path"], error=receipt["error"])
            return {"deliverable_projection_error": receipt["error"]}
        receipt.update(status="saved", path=path)
        self.append_transcript("deliverable_projected", artifact=artifact_id,
                               path=path, version=version)
        return {"deliverable_projected_to": path}

    def mark_frozen(self, artifact_id: str, metadata_patch: dict | None = None,
                    *, frozen_at: str | None = None, expected_version: int | None = None,
                    expected_hash: str | None = None) -> dict:
        """冻结 head：账本一行，文件一个字节不动。返回冻结后的 record。

        文件哈希 = 正文哈希 = 账本钉死的那个哈希；此前冻结要原地改写文件，
        账本钉的是改写后的文件而 content_hash 只描述正文，两个哈希天然分叉。
        `frozen_at` 只给转发场景用（沿用上游冻结的时刻），默认取现在。
        """
        for store in self._stores():
            if store.head(artifact_id) is not None:
                return store.freeze(artifact_id, metadata_patch=dict(metadata_patch or {}),
                                    by_node=self.node_type, by_run=self.run_id,
                                    frozen_at=frozen_at, expected_version=expected_version, expected_hash=expected_hash)
        raise KeyError(artifact_id)

    def retire_artifact(self, artifact_id: str, reason: str) -> bool:
        """撤下一个未冻结的身份（文件删掉、账本留行）。冻结的拒绝。"""
        for store in self._stores():
            if store.head(artifact_id) is not None:
                return store.retire(artifact_id, reason=reason,
                                    by_node=self.node_type, by_run=self.run_id)
        return False

    def undo_last_overwrite(self) -> dict | None:
        """撤销最近一次覆盖：把 run 内快照的正文作为**新一版**写回（留痕，不删账）。"""
        rec = self.hook_state.get("_last_artifact_overwrite")
        if not rec:
            return None
        artifact_id = str(rec.get("artifact_id") or "")
        head = self.artifact_head(artifact_id)
        if head is None:
            return {"status": "error", "error": f"找不到 {artifact_id}"}
        if head.frozen and head.frozen_version == head.version:
            return {"status": "error", "error": f"{artifact_id} 当前已冻结 —— 冻结产物不可回滚。"}
        versions = self.artifact_versions(artifact_id)
        wanted = int(rec.get("version") or 0)
        previous = next((v for v in versions if int(v.get("version") or 0) == wanted), None)
        if previous is None or previous.get("content") is None:
            return {"status": "error", "error": f"v{wanted} 的快照已不存在"}
        restored_metadata = dict(previous.get("metadata") or {})
        from .artifact_delivery import SUBMISSION_FIELD
        restored_metadata.pop(SUBMISSION_FIELD, None)  # editing cannot revive a former submission
        restored = self.save_artifact(head.artifact_type, head.name, str(previous.get("content") or ""),
                                      metadata=restored_metadata)
        self.hook_state.pop("_last_artifact_overwrite", None)
        self.append_transcript("artifact_undo", artifact_id=artifact_id,
                               restored_version=wanted, as_version=restored.get("version"))
        return {"status": "success", "artifact_id": artifact_id,
                "restored_version": wanted, "version": restored.get("version")}

    def artifact_versions(self, artifact_id: str, *, only_version: int | None = None) -> list[dict]:
        """一个身份的全部已知版本，版本号升序（末位 = head）。旧版正文来自
        run 内快照或 git 历史；找不到时 content 为空但 content_hash 永远在。"""
        for store in self._stores():
            if store.head(artifact_id, include_saves=False) is not None:
                return store.versions(artifact_id, only_version=only_version)
        return []

    def artifact_version(self, artifact_id: str, version: int) -> dict | None:
        """Read one deposited revision without opening the other historical bodies."""
        return next(iter(self.artifact_versions(artifact_id, only_version=version)), None)

    def latest_frozen_artifact(self, artifact_id: str) -> dict | None:
        """这个身份最新的**冻结**版本。head 若冻结就是它自己；从未冻结 → None。

        修订期间（head 是未冻结草稿）这里返回的仍是上一个冻结版 —— 但**治理
        新 run 必须 fail-loud 而不是静默用它**（见 experiment 的
        load_run_contract）。
        """
        for store in self._stores():
            if store.head(artifact_id) is not None:
                return store.latest_frozen(artifact_id)
        return None

    def _artifact_display_path(self, path: Path) -> str:
        """产物的可读相对路径 —— 按它真正的锚点算，不按固定层数猜。"""
        worktree = getattr(self, "project_worktree", None)
        if worktree:
            try:
                return str(Path(path).resolve().relative_to(Path(worktree).resolve()))
            except ValueError:
                pass
        try:
            return str(Path(path).relative_to(self.root.parent.parent))
        except ValueError:
            return str(path)

    def _artifact_head(self, reference: str, *, include_saves: bool = True):
        stores = self._stores()
        for store in stores:
            head = store.head(reference, include_saves=include_saves)
            if head is not None:
                return store, head
        # Exact registered file paths are another spelling of the same native
        # object. An arbitrary file never becomes an artifact by this lookup.
        from core.project_workspace import resolve_tool_path
        try:
            target = resolve_tool_path(self, reference, write=False).resolve()
        except (ValueError, PermissionError, OSError, TypeError):
            return None
        candidates = [(store, head) for store in stores for head in store.heads().values()
                      if store.abs_path(head).resolve() == target]
        if len(candidates) > 1:
            raise ValueError("The selected file has more than one native record identity")
        return candidates[0] if candidates else None

    def resolve_artifact_id(self, reference: str) -> str | None:
        selected = self._artifact_head(reference, include_saves=False)
        return selected[1].artifact_id if selected else None

    def read_artifact(self, artifact_id: str) -> dict | None:
        selected = self._artifact_head(artifact_id, include_saves=False)
        record = selected[0].record(selected[1].artifact_id) if selected else None
        if record and record.get("latest_delivery_observation"):
            # Keep the regular reader's last known review/quality facts current.
            # A peer examines the immutable subject identified by its native stamp.
            from .artifact_delivery import delivery_metadata
            if self.node_type != "_reviewer":
                record["metadata"] = delivery_metadata(record)
                record["delivery_observation_at"] = record["latest_delivery_observation"]["created_at"]
            record.pop("latest_delivery_observation")
        return record

    def read_deposited_artifact(self, artifact_id: str) -> dict | None:
        record = self.read_artifact(artifact_id)
        if not record or not record.get("delivery_observation_at"):
            return record
        selected = self._artifact_head(artifact_id, include_saves=False)
        original = selected[0].record(selected[1].artifact_id) if selected else None
        if original and original["version"] == record["version"] and original["content_hash"] == record["content_hash"]:
            original.pop("latest_delivery_observation", None)
            return original
        return next((r for r in reversed(self.artifact_versions(artifact_id))
                     if r["version"] == record["version"] and r["content_hash"] == record["content_hash"]), None)

    def find_artifact_path(self, artifact_id: str) -> Path | None:
        """artifact 正文文件的落盘路径。

        大产物不该整份进上下文 —— 调用方需要能把**文件**交给 execute_python 去
        算。搜索顺序与 `read_artifact` 完全一致："读到的是哪一份"和"路径指向
        哪一份"必须是同一个答案。
        """
        selected = self._artifact_head(artifact_id, include_saves=False)
        return selected[0].abs_path(selected[1]) if selected else None

    def list_artifacts(self, artifact_type: str | None = None,
                       own_only: bool = False) -> list[dict]:
        """own_only=True 按账本上的节点类型和运行编号筛选本轮产出。

        跨节点读是给**协作**用的（下游取料、orchestrator 看全局）。但"本 run
        产出了什么"是**归属**问题 —— executor 的 produced_types、summary、
        交付判定都必须用 own_only，否则上游节点的产物会被算成本 run 的产出。

        **返回顺序是契约的一部分：按 created_at 升序，末位 = 最新。**
        全仓 7 处调用方无一例外地写 `artifacts[-1]` 表示"最新的那份"。

        运行时记录（run_local 类型）不是"产出"：只有指名要它的调用方才看得到。
        不滤的话它们会混进"可用的上游 artifact"提示、produced_types、引用完整性
        的新 id 清单。
        """
        from core.naming import canonical_artifact_type, same_node
        from shared.lib.artifact_policy import is_run_local

        if artifact_type:
            artifact_type = canonical_artifact_type(artifact_type)

        seen: set[str] = set()
        rows: list[tuple[tuple[str, str], dict]] = []
        for store in self._stores():
            for head in store.heads().values():
                if head.artifact_id in seen:
                    continue
                if artifact_type and head.artifact_type != artifact_type:
                    continue
                if not artifact_type and is_run_local(head.artifact_type):
                    continue
                if own_only and (not same_node(head.produced_by_node_type, self.node_type)
                                 or head.produced_by_run_id != self.run_id):
                    continue
                seen.add(head.artifact_id)
                entry = {
                    "id": head.artifact_id,
                    "type": head.artifact_type or "(unknown)",
                    "name": head.name or head.artifact_id,
                    "owner_node": head.produced_by_node_type,
                }
                # Freeze both ends of a scientific comparison. A late Writing
                # return must never pick up a newer manuscript at the same id.
                pin = (self.node_type == "experiment"
                       or (self.node_type == "data" and head.artifact_type == "dataset")
                       or (self.node_type == "writing" and head.artifact_type == "manuscript"
                           and not head.metadata.get("snapshot_for_run_id"))
                       or (self.node_type in {"observation", "derivation"}
                           and (self.hook_state.get("node_inputs") or {}).get("study_comparison")))
                if own_only and pin and head.saves[-1].get("by_run") == self.run_id:
                    from core.ledger import sha256_text
                    content = store._read_content(head)
                    if content is not None and sha256_text(content) == head.sha256:
                        entry.update(version=head.version, content_hash=head.sha256)
                rows.append(((head.created_at or "", head.artifact_id), entry))
        rows.sort(key=lambda item: item[0])
        return [entry for _, entry in rows]

    def _next_artifact_timestamp(self) -> str:
        """产物的登记时刻 —— 在本 State 内**严格单调**，不指望时钟粒度。

        为什么不能直接用 `datetime.now()`（2026-08-22 CI 实测）：
        `test_auto_resolve_picks_latest_on_ambiguity` 用 `time.sleep(0.01)` 制造
        "一先一后"，容器里时钟粒度一粗，两次 now() 就返回同一个字符串。而时间戳
        并列时"哪个更新"这个信息**根本不存在** —— `_artifact_order_key` 的第二元
        （文件名）只让顺序**确定**，不让它**正确**：字典序里 `h_new` < `h_old`，
        后写入的反而被判成更旧。表现是 CI 偶发红，真实语义是"选最新"会选错。

        时序是**写入方的事实**，不是时钟的事实。同一个 State 连续登记两份产物，
        先后顺序它自己完全知道，没有理由去问一个精度不确定的时钟。这与
        「序号计数器必须由库发」是同一条：能由写入方保证的单调，别指望外部来源。

        跨 State 实例（跨进程、跨 run）退化为普通 now() —— 那种场景下两次写入
        之间隔着调度和 LLM 调用，并列的概率可以忽略。
        """
        now = datetime.now(timezone.utc)
        last = getattr(self, "_last_artifact_ts", None)
        if last is not None and now <= last:
            now = last + timedelta(microseconds=1)
        self._last_artifact_ts = now
        return now.isoformat()

    # ── Memory v2.1（wet ledger）──────────────────────────────────────────
    #
    # 重新设计：4 kinds + lifecycle + 内容寻址 id
    #
    # kind:
    #   directive   - 运行时 user/agent 给的临时指令（可能升 PROFILE/PROJECT）
    #   observation - agent 注意到但未确认的现象（可能升 KB claim）
    #   decision    - agent 自己的方法学选择（可能升 KB decision）
    #   todo        - 给未来 self/其它节点的 reminder
    #
    # lifecycle status: active | promoted | archived | superseded
    #
    # 物理：内容寻址 id（防重复），append-only + rewrite-on-update。

    def save_memory(self, kind: str, text: str,
                     tags: list[str] | None = None,
                     applies_to_node: str | None = None,
                     expires_at: str | None = None) -> dict:
        """写一条 memory。返回 (record, created)。

        kind ∈ {directive, observation, decision, todo}
        """
        import hashlib

        from shared.lib.kb_schema import normalize

        if kind not in ("directive", "observation", "decision", "todo"):
            raise StateContractError(f"kind 必须 ∈ directive/observation/decision/todo，得到 {kind!r}")
        if not text or not text.strip():
            # 判决拆除（verdicts_core state:725）：空 memory 不写=无损，如实返回。
            return {"id": None, "created": False, "noop": "empty_text"}

        # 内容寻址 id：sha8(kind + normalize(text))
        sig = f"{kind}|{normalize(text)}"
        mem_id = "mem_" + hashlib.sha256(sig.encode("utf-8")).hexdigest()[:8]
        now = datetime.now(timezone.utc).isoformat()

        # 读 + 检查重复（同 id 不重复写）
        existing = self.list_memory()
        for r in existing:
            if r.get("id") == mem_id:
                # 同内容已存在：更新 last_referenced_at（lightweight refresh）
                return r

        record = {
            "id": mem_id,
            "kind": kind,
            "text": text,
            "tags": tags or [],
            "applies_to_node": applies_to_node,
            "created_at": now,
            "created_by_run_id": self.run_id,
            "created_by_node_type": self.node_type,
            "status": "active",
            "expires_at": expires_at,
            "last_referenced_at": now,
        }
        self.memory_path.parent.mkdir(parents=True, exist_ok=True)
        with self.memory_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        return record

    def list_memory(self) -> list[dict]:
        """读全部 memory 记录（含已 archived / promoted）。"""
        if not self.memory_path.exists():
            return []
        out: list[dict] = []
        for line in self.memory_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    def search_memory(self, query: str = "",
                      kind: str | None = None,
                      status: str = "active",
                      tags: list[str] | None = None,
                      applies_to_node: str | None = None,
                      limit: int = 20) -> list[dict]:
        """检索 memory。默认只返 active（promoted/archived 默认隐藏）。

        kind: 过滤 kind（directive/observation/decision/todo）
        status: 'active' / 'promoted' / 'archived' / 'all'
        """
        recs = self.list_memory()

        if status != "all":
            recs = [r for r in recs if r.get("status", "active") == status]
        if kind:
            recs = [r for r in recs if r.get("kind") == kind]
        if applies_to_node:
            # 匹配 applies_to_node = None（适用所有节点）或精确等于
            recs = [r for r in recs
                     if r.get("applies_to_node") in (None, applies_to_node)]

        q = (query or "").lower()
        if q:
            recs = [r for r in recs if q in (r.get("text") or "").lower()]

        want_tags = set(tags or [])
        if want_tags:
            recs = [r for r in recs
                     if want_tags & set(r.get("tags") or [])]

        return recs[:limit]

    def get_memory(self, mem_id: str) -> dict | None:
        for r in self.list_memory():
            if r.get("id") == mem_id:
                return r
        return None

    # ── Transcript ──────────────────────────────────────────────────────────
    #: 这一次提交（用户的一句话 / 一次插话）的身份。**每条 transcript 事件都盖**
    #: —— 见 `append_transcript`。
    #:
    #: RFC 异步运行时 P1-5（借鉴 Codex SQ/EQ，附录 S1）：「事件端到端带
    #: submission id，回答锚回提问」。
    #:
    #: 为什么要它：UI 要回答「这条输出是在回应我哪句话」。此前每种事件各自手工
    #: 带一个锚字段（`replies_to_message_id` / `message_id` / …），谁忘了带谁就
    #: 渲染错位 —— 实测修过两次同款（决策呈递把回答渲染在提问上面、右栏箭头跳到
    #: 最后一张同类卡）。逐个补是名单式护栏，新事件默认漏。
    #:
    #: 盖在 `append_transcript` 这个**唯一出口**上，一处盖全。
    submission_id: str = ""
    # An unattended assignment can span several turns and an in-flight steering message.
    unattended_submission_id: str = ""

    @property
    def planned_stop_policy_id(self) -> str | None:
        """本 run 是否被**派发方**授权中途停止作业；没授权就是 None（#1084 第二节）。

        授权是 run 级的（「这个任务允许中途停下作业」），由派发方在子 run 开工前
        给出、Core 冻住，子 run 只能引用。执行者不能自己给自己发授权 —— 那正是
        「引文逐字出自任务正文」这条判据挡不住的东西。真相源在
        `core/stop_authorization.py`，这里只是子 run 读得到的那个入口。
        """
        from .stop_authorization import planned_stop_policy_id

        return planned_stop_policy_id(self)

    def append_transcript(self, event_type: str, **payload: Any) -> None:
        record = {
            "event": event_type,
            "at": datetime.now(timezone.utc).isoformat(),
            **payload,
        }
        if event_type in {"run_start", "loop_start", "loop_resume", "tool_call", "interrupt_tool"}:
            from core.runtime_build import facts

            record["runtime_build"] = facts()
        if self.tenant_id:
            record["tenant_id"] = self.tenant_id
        if self.session_id:
            record["session_id"] = self.session_id
        # Parent transcripts span studies. Stamp their dispatch edges as well.
        if event_type.startswith("subagent_call_"):
            if scope := research_scope(self):
                record["research_scope"] = scope
        if event_type in {"tool_result", "tool_result_recovered", "decision_action_authorized"}:
            from core.conversation_store import conversation_workspace

            if workspace := conversation_workspace(self):
                record["conversation_workspace"] = workspace
        # 不覆盖调用方显式给的值：子节点 run 可能在转述父级的提交。
        if self.submission_id and "submission_id" not in record:
            record["submission_id"] = self.submission_id
        if self.unattended_submission_id and self.unattended_submission_id != self.submission_id:
            record["work_submission_id"] = self.unattended_submission_id
        # run 目录此前由 artifacts_dir 属性顺手建出来；现在没有那个副作用，
        # 记录事件的一方自己保证目录在。
        self.transcript_path.parent.mkdir(parents=True, exist_ok=True)
        from core.secrets import redact
        record = redact(record)
        from core.workspace_transcript import encode_workspace_record
        line = encode_workspace_record(record, self.transcript_path)
        with self.transcript_path.open("a", encoding="utf-8") as f:
            f.write(line.decode("utf-8"))
        transcript_notifications.appended(self.transcript_path)

    # ── Summary ─────────────────────────────────────────────────────────────
    def write_summary(self, summary: dict) -> None:
        if self.tenant_id:
            summary.setdefault("tenant_id", self.tenant_id)
        if self.session_id:
            summary.setdefault("session_id", self.session_id)
        self.summary_path.write_text(
            json.dumps(summary, indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )

    # ── KB JSONL ───────────────────────────────────────────────────────────
    #
    # 设计原则：
    #   1. 内容寻址 ID：id = "<entity>_<sha8(normalized_signature)>"
    #      → 同样的输入永远产生同一 id；并发写不会双插。
    #   2. Upsert 语义：write_kb(entity, record) 若 id 已存在则按 schema 合并
    #   3. 文件锁：跨进程并发安全（shared.lib.filelock，POSIX 与 Windows 都真锁）。
    #   4. 重写文件：upsert 触发 read-merge-write，原子 rename。
    #      O(N) 每次写，几千条以下 fine。要更快换真 DB。
    #
    # 物理布局（v3，唯一存活版本）：
    #   ~/.harness-framework/org/kb_{concepts,claims,experiments,chunks}.jsonl
    #   <project_root>/kb_{concepts,claims,experiments,chunks}.jsonl
    #
    # 每条 record 带 `scope` 字段（org/project），写入路径由 scope 决定。
    # 4 个 entity：concepts/claims/experiments/chunks。
    # 旧 synthesis/hypothesis/question/opportunity/decision/failure 全合 claim
    # 的 claim_type 字段（10 个 claim_type）。

    def _read_kb_records(self, path: Path) -> list[dict]:
        """KB 读取的唯一咽喉：读者有十几个，逐个解析就是十几份会各自演化的抄件。"""
        if not path.exists():
            return []
        out: list[dict] = []
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                raise StateContractError(f"Corrupt KB: {path.name}:{number}; repair before writing") from exc
            if not isinstance(rec, dict):
                raise StateContractError(f"Corrupt KB object: {path.name}:{number}")
            out.append(rec)
        return out

    def _write_kb_records(self, path: Path, records: list[dict]) -> None:
        """Commit revisions then replace the authoritative head, under its lock."""
        from core.kb_history import prepare
        previous = {r.get("id"): r for r in self._read_kb_records(path)}
        for record in records:
            if path.stem == "kb_claims":
                old = previous.get(record.get("id")) or {}
                pinned = {p.get("source_id"): p for p in old.get("evidence_links") or []}
                from core.knowledge_retrieval import capture_evidence
                # Preserve the citation's original version when re-writing the claim.
                fresh = capture_evidence(self, {"sources": [s for s in record.get("sources") or [] if s not in pinned]})
                fresh_by_id = {p["source_id"]: p for p in fresh}
                record["evidence_links"] = [pinned.get(s) or fresh_by_id[s] for s in record.get("sources") or []]
            prepare(path, previous.get(record.get("id")), record)
        self._publish_kb(path, "".join(json.dumps(r, ensure_ascii=False) + "\n"
                                       for r in records).encode())

    def _publish_kb(self, path: Path, data: bytes) -> None:
        from core.kb_history import atomic_write
        atomic_write(path, data)

    # ────────────────────────────────────────────────────────────────────────
    # KB v3 API：按 record.scope 路由
    # ────────────────────────────────────────────────────────────────────────
    #
    # v3 物理布局：
    #   ~/.harness-framework/org/kb_{concepts,claims,experiments,chunks}.jsonl
    #   <project_root>/kb_{concepts,claims,experiments,chunks}.jsonl
    #
    # 每条 record 带 `scope` 字段（org/project），写入路径由 scope 决定（不再按
    # entity_type 一刀切）。v3 只有 4 个 entity；旧 synthesis/hypothesis/... 都
    # 合并进 claim（按 claim_type 字段区分）。

    _KB_ENTITIES = ("concepts", "claims", "experiments", "chunks")

    def _kb_path(self, entity: str, scope: str) -> Path:
        if entity not in self._KB_ENTITIES:
            raise StateContractError(f"v3 only supports {self._KB_ENTITIES}, got {entity!r}")
        if scope == "org":
            return _org_root() / f"kb_{entity}.jsonl"
        if scope == "project":
            managed = self.project_worktree and (Path(self.project_worktree) / ".research/workspace.json").is_file()
            base = (Path(self.project_worktree) / ".research/knowledge" if managed
                    else self.project_root if self.project_root else self.root)
            base.mkdir(parents=True, exist_ok=True)
            return base / f"kb_{entity}.jsonl"
        raise StateContractError(f"scope must be 'org' or 'project', got {scope!r}")

    def _kb_read_paths(self, entity: str) -> list[Path]:
        """v3 读时扫两层（project 优先，org 兜底）。"""
        return [
            self._kb_path(entity, "project"),
            self._kb_path(entity, "org"),
        ]

    def _find_path_for_kb_id(self, entity: str, kb_id: str) -> Path | None:
        for path in self._kb_read_paths(entity):
            if not path.exists():
                continue
            for r in self._read_kb_records(path):
                if r.get("id") == kb_id:
                    return path
        return None

    def write_kb(self, entity: str, record: dict,
                     *, curator_run_id: str | None = None,
                     skip_semantic_dedup: bool = False,
                     ingest_point: str = "kb.write") -> tuple[dict, bool]:
        """v3 KB 写入：按 record.scope 路由，自动校验 + 填默认 + merge upsert。

        record 必须含 scope（或调用前用 smart_default_scope 填）。
        校验失败 raise kb_schema.SchemaValidationError。
        返回 (final_record, created)。

        相似度仅提示近邻，不删新观察，也不推断实验独立性。
        同一科学身份才走精确 upsert；全部条件参与普通 claim 身份。

        `skip_semantic_dedup=True` 跳过（curator revert / 内部 helper 用）。

        `ingest_point`：谁在往 KB 里写（见证上记的入库点）。晋升 / 采纳传
        `kb.promote` / `kb.adopt`，其余都是 `kb.write`。
        """
        from shared.lib.external_content import (
            WITNESS_FIELD,
            merge_witnesses,
            witness_at_ingest,
        )
        from shared.lib.kb_schema import (
            compute_kb_id,
            fill_defaults,
            merge_kb_record,
            smart_default_scope,
            validate_record,
        )

        now = datetime.now(timezone.utc).isoformat()

        # ★ v3：自动填 created_by_user_id（防忘 + 团队共享必备）
        if "created_by_user_id" not in record:
            try:
                from core.identity import current_user_id
                record["created_by_user_id"] = current_user_id()
            except Exception:
                record["created_by_user_id"] = "anonymous"

        # scope 智能默认
        if "scope" not in record:
            record["scope"] = smart_default_scope(entity, record)

        # #730：外部内容进 KB 的咽喉（论文切片、网页、别的项目晋升上来的结论都从这里
        # 进）。不拦 —— 只有 harness 控制标签在这里就地中和（存储里从此没有活的
        # `</framework-notice>`），模式表看到的东西落成见证跟着记录走；读的时候由数据框
        # 呈现、判决现算。必须在算 id 之前：内容寻址算的是真正落盘的那份文字。
        # 调用方带进来的见证（晋升时从 project 记录带过来的）并进去，不会被洗掉。
        _carried = record.get(WITNESS_FIELD)
        record, _witness = witness_at_ingest(
            {k: v for k, v in record.items() if k != WITNESS_FIELD},
            via=ingest_point, prior=[_carried])
        if _witness:
            record[WITNESS_FIELD] = _witness

        # 算 id（内容寻址）
        kb_id = compute_kb_id(entity, record)
        record = {**record, "id": kb_id}

        # fill defaults
        record = fill_defaults(entity, record, now=now)

        # ── Phase B: semantic dedup（写之前查近邻）──────────────────────────
        dedup_info: dict | None = None
        # RFC 2026-08-18：结构化身份的 hypothesis claim **不进语义去重**。
        # 它的身份是 (预注册身份, 问题 id)，机械精确 —— 语义近邻在这里只有两种
        # 可能：同 id（上面 upsert 已处理成修订）或真的不同问题（不该 merge）。
        # 旧行为在 0.95 命中时静默 merge、只并 sources，把修订的全部实质
        # （falsification_criteria 等）丢掉（#395-2 的直接凶手）。
        structural_claim = (
            entity == "claims"
            and record.get("claim_type") == "hypothesis"
            and (record.get("hypothesis_id") or "").strip()
            and (record.get("prereg_artifact_id") or record.get("working_study_scope") or "").strip()
        )
        if not skip_semantic_dedup and entity in ("claims", "concepts") \
                and not structural_claim:
            dedup_info = self._semantic_dedup_check(entity, record)
            # 相似提示附在 derived 中，不改变写入身份或证据。
            if dedup_info:
                record.setdefault("derived", {})
                record["derived"]["dedup_info"] = dedup_info

        # 校验（hypothesis 强校验 + Phase C 高阶门槛等）
        validate_record(entity, record)

        if curator_run_id:
            record["created_by_curator_run_id"] = curator_run_id

        # 找已存在记录（可能跨 scope；以已存在的为准）
        target_path = self._find_path_for_kb_id(entity, kb_id)
        if target_path is None:
            target_path = self._kb_path(entity, record["scope"])
        target_path.parent.mkdir(parents=True, exist_ok=True)

        created = False
        with _kb_file_lock(target_path):
            existing = self._read_kb_records(target_path)
            # Preserve references to pre-migration IDs, but only when the full
            # new identity (including every supplied condition) agrees.
            for candidate in existing:
                if compute_kb_id(entity, candidate) == kb_id:
                    kb_id = candidate["id"]
                    record["id"] = kb_id
                    break
            existing_by_id = {r.get("id"): (idx, r) for idx, r in enumerate(existing)}

            if kb_id in existing_by_id:
                idx, old = existing_by_id[kb_id]
                if compute_kb_id(entity, old) != compute_kb_id(entity, record):
                    raise StateContractError("KB ID collision: different scientific identities cannot be merged")
                merged = merge_kb_record(entity, old, record, now=now)
                # 见证只累积：同一条再写一遍不能把上次看到的东西洗掉。
                _w = merge_witnesses(old.get(WITNESS_FIELD), record.get(WITNESS_FIELD))
                if _w:
                    merged[WITNESS_FIELD] = _w
                existing[idx] = merged
                self._write_kb_records(target_path, existing)
                final = merged
            else:
                record["updated_at"] = now
                existing.append(record)
                self._write_kb_records(target_path, existing)
                final = record
                created = True

        # 写入成功后追加 embedding 到 vector index（best-effort，失败仅 log）
        if entity in ("claims", "concepts") and not skip_semantic_dedup:
            try:
                self._append_embedding_to_index(entity, final)
            except Exception as e:
                import logging as _l
                _l.getLogger("state.kb").warning(
                    "append embedding for %s failed: %s（写 jsonl 成功，索引落后）",
                    final.get("id"), e,
                )

        # Phase F: dreaming scheduler hook（仅 created/merged 的 claim & concept）
        try:
            from core.dreaming_scheduler import on_kb_write
            on_kb_write(self.project_id, entity=entity, record=final)
        except Exception as e:
            import logging as _l
            _l.getLogger("state.kb").debug(
                "dreaming_scheduler.on_kb_write failed: %s", e,
            )

        return final, created

    def supersede_older_chunks(self, origin_artifact_id: str, *,
                               new_chunk_id: str, new_version: int) -> list[str]:
        """同一 artifact 身份的旧版 chunk 全部打 superseded_by（RFC 2026-08-18）。

        谱系由框架闭合，模型零参与。行永不删；已 superseded 的不重打。
        """
        now = datetime.now(timezone.utc).isoformat()
        superseded: list[str] = []
        for rec in self.list_kb("chunks"):
            if rec.get("id") == new_chunk_id:
                continue
            if str(rec.get("origin_artifact_id") or "") != str(origin_artifact_id):
                continue
            if rec.get("superseded_by_chunk_id"):
                continue
            try:
                old_version = int(rec.get("origin_artifact_version") or 1)
            except (TypeError, ValueError):
                old_version = 1
            if old_version >= int(new_version):
                continue
            target_path = self._find_path_for_kb_id("chunks", rec["id"])
            if target_path is None:
                continue
            with _kb_file_lock(target_path):
                records = self._read_kb_records(target_path)
                for i, r in enumerate(records):
                    if r.get("id") != rec["id"]:
                        continue
                    r["superseded_by_chunk_id"] = new_chunk_id
                    r["superseded_at"] = now
                    r["updated_at"] = now
                    records[i] = r
                    superseded.append(rec["id"])
                    break
                self._write_kb_records(target_path, records)
        return superseded

    # ── Phase B helpers: semantic dedup + 索引同步 ──────────────────────────

    def _semantic_dedup_check(self, entity: str, record: dict) -> dict | None:
        """查 top-K 语义相似的同 entity_type record。

        返回 warn_similar 候选或 None；所有非精确记录都照常保存。
        相似分数不是同一断言、证据支持或独立复现的证明。

        env: HARNESS_DISABLE_SEMANTIC_DEDUP=1 → 测试 / CI 跳过 embed 模型加载。
        """
        if os.getenv("HARNESS_DISABLE_SEMANTIC_DEDUP") == "1":
            return None
        try:
            from core.embeddings import get_default_embedding_client
            from core.kb_embedding_text import (
                claim_to_embed_text,
                concept_to_embed_text,
            )
            from core.kb_vector_index import (
                project_index,
                query_across_scopes,
                rebuild_if_needed,
            )
            client = get_default_embedding_client()
        except Exception as e:
            import logging as _l
            _l.getLogger("state.kb").debug(
                "semantic dedup unavailable: %s", e,
            )
            return None

        # 懒初始化：首次调时确保索引跟当前 model/template signature 一致
        try:
            rebuild_if_needed("org", client=client)
            if self.project_id:
                rebuild_if_needed("project", project_index(self), client=client)
        except Exception as e:
            import logging as _l
            _l.getLogger("state.kb").warning(
                "vector index init failed: %s", e,
            )
            return None

        # 拼 embed text
        try:
            if entity == "claims":
                text = claim_to_embed_text(
                    record,
                    concept_lookup=self._concept_lookup_for_embed,
                    claim_lookup=self._claim_lookup_for_embed,
                )
            else:
                text = concept_to_embed_text(record)
            vec = client.embed([text])[0]
        except Exception as e:
            import logging as _l
            _l.getLogger("state.kb").warning(
                "embed failed for record %s: %s", record.get("id"), e,
            )
            return None

        # 查 top-K
        try:
            hits = query_across_scopes(
                entity, vec, top_k=5,
                project_id=project_index(self),
                exclude_ids=[record.get("id")],
                min_cosine=0.80,
            )
        except Exception as e:
            import logging as _l
            _l.getLogger("state.kb").warning("query_across_scopes failed: %s", e)
            return None

        if not hits:
            return None

        # ── 真模型 cosine 调优（v0.3.2.1 dogfood）─────────────────────────
        # multilingual-e5-small 实测：
        #   同义不同字面（同 scope）cosine = 0.92-0.94（不够 0.95 但已显著高）
        #   同字面不同 scope cosine = 0.987（高 cosine 不等于 same claim）
        #   完全无关主题 cosine = 0.85+（model base 整体偏高）
        # 所以纯 cosine 阈值不够 —— **必须配 scope / claim_type 严格 match check**
        # 防字面同 scope 不同误 merge。
        WARN_COSINE = 0.85       # 走 warn 让 LLM 看

        top_id, top_cos, _scope = hits[0]
        # Similarity can nominate related knowledge, never authorize deleting
        # a new observation, changing conditions or counting a replication.
        # Exact identity still follows the validated upsert path.
        if top_cos >= WARN_COSINE:
            return {
                "action": "warn_similar",
                "candidates": [
                    {"id": h[0], "cosine": h[1], "scope": h[2]}
                    for h in hits[:5]
                ],
            }
        return None

    def _safe_to_auto_merge(
        self, entity: str, target: dict, new_record: dict,
    ) -> bool:
        """是否可以 auto-merge 两个 KB record。**严格 scope / type match**。

        防 multilingual-e5 在短文本上的"字面同 scope 不同 cosine ≈ 0.99"误判。
        """
        if entity == "concepts":
            # concept_type 必须同（method vs dataset 即使名字像也不该 merge）
            if target.get("concept_type") != new_record.get("concept_type"):
                return False
            # v3.2（2026-07 KB 审计 Bug#1）：**身份类实体禁止按主题相似度自动合并**。
            # person / group 的"描述相似"= 主题相似（同一篇论文的 3 位共同作者
            # 描述都提"LJ cutoff in alchemical FE"，cosine 0.92+），不是同一实体。
            # 实测事故：Whitmore/Ramezani/Sharma 三位作者被并成一个 concept 的 aliases。
            # 原则：概率性判据（embedding）只能 propose，不能对身份实体直接执行 mutation。
            # → 返 False 让上层落到 warn_similar（写新 record + dedup 警告，不合并）。
            if new_record.get("concept_type") in ("person", "group"):
                return False
            return True

        if entity == "claims":
            # claim_type 必须同
            if target.get("claim_type") != new_record.get("claim_type"):
                return False
            # v3.3（#395-Issue2）：**绑在不同冻结预注册上的两条 claim 是修订，
            # 不是重复** —— 哪怕措辞几乎一样。
            #
            # 与上面 person/group 那条同源：高 cosine 说明"讲的是同一个话题"，
            # 不说明"是同一个承诺"。hypothesis 是有锚点的承诺，锚点就是它绑的
            # 那份 frozen prereg。
            #
            # 实测事故（jicq E2E 流体力学，Study3 假设4/5）：hypothesis 冻了
            # prereg v5、带**新的** falsification_criteria_structured 重建 claim，
            # 语义命中上一版 → _semantic_merge_into 只合并 sources，把新判据和新
            # prereg_chunk_id **整个丢掉**，返回旧记录；validate_analysis_outputs
            # 于是照样失败，而改措辞还是命中（同义 cosine 依旧 ≥0.90）——
            # 节点没有任何确定性的修复路径，连着 5 次 incomplete 到 blocked。
            #
            # 这里只放开"新建"，不改写旧记录：冻结的承诺不可被覆盖（架构审计
            # 高危项"prereg 冻结可绕"），修订走新记录 + supersede 语义。
            t_prereg = (target.get("prereg_chunk_id") or "").strip()
            n_prereg = (new_record.get("prereg_chunk_id") or "").strip()
            if t_prereg != n_prereg:
                return False
            # scope_dimensions 关键字段（dataset / regime / task）必须**严格同**
            # —— 都有则比较；只一方有则不匹配（信息不对称难判等价）
            tgt_dims = target.get("scope_dimensions") or {}
            new_dims = new_record.get("scope_dimensions") or {}
            for key in set(tgt_dims) | set(new_dims):
                t_val = tgt_dims.get(key)
                n_val = new_dims.get(key)
                # 都有 → 必须严格相等
                if t_val and n_val and t_val != n_val:
                    return False
                # 一方有一方无 → 信息不对称，保守 not merge
                if (t_val is None) != (n_val is None):
                    if t_val is None and n_val is None:
                        continue
                    return False
            # scope itself (org vs project) 不影响 merge 判断（scope routing 由 jsonl 决定）
            return True

        # 其它 entity 默认允许
        return True

    def _concept_lookup_for_embed(self, cid: str) -> dict | None:
        """给 embedding template 用：concept_id → record。跨 scope 查。"""
        rec = self.get_kb_record("concepts", cid)
        return rec

    def _claim_lookup_for_embed(self, cid: str) -> dict | None:
        rec = self.get_kb_record("claims", cid)
        return rec

    @staticmethod
    def _compute_new_independent_sources(
        existing_sources: list[str], new_sources: list[str],
    ) -> list[str]:
        """简单 source 独立性：去掉 existing 中已有的 source string。

        v1：纯 string 比较。Future: 解析 doi: / arxiv: prefix，同 paper 不同 chunk
        不视作独立。
        """
        existing_set = set(existing_sources)
        return [s for s in new_sources if s and s not in existing_set]

    def _append_embedding_to_index(self, entity: str, record: dict) -> None:
        """写 jsonl 成功后，把 embedding 加进 vector index。

        懒：用单例 client + 同步追加。索引未初始化时静默跳过（caller 之后 rebuild）。

        env: HARNESS_DISABLE_SEMANTIC_DEDUP=1 → 跳过（测试/CI）。
        """
        if os.getenv("HARNESS_DISABLE_SEMANTIC_DEDUP") == "1":
            return
        from core.embeddings import get_default_embedding_client
        from core.kb_embedding_text import (
            claim_to_embed_text,
            concept_to_embed_text,
        )
        from core.kb_vector_index import append_one, project_index, should_rebuild, rebuild_scope, _source_fingerprints

        client = get_default_embedding_client()
        scope = "project" if record.get("scope") == "project" else "org"
        proj = project_index(self) if scope == "project" else None
        if should_rebuild(scope, proj, client=client, check_source=False):
            rebuild_scope(scope, proj, client=client)
        generation = _source_fingerprints(scope, proj)
        if entity == "claims":
            text = claim_to_embed_text(
                record,
                concept_lookup=self._concept_lookup_for_embed,
                claim_lookup=self._claim_lookup_for_embed,
            )
        else:
            text = concept_to_embed_text(record)
        vec = client.embed([text])[0]
        append_one(entity, record["id"], vec, scope, proj, embedding_text=text,
                   expected_record=record, expected_source=generation)

    def list_kb(self, entity: str,
                    *, scope_filter: str | None = None) -> list[dict]:
        """v3 列 entity 所有 record。

        scope_filter=None 跨 project + org；'project' 仅项目；'org' 仅 org。
        同 id 去重，project 层优先（让项目可 shadow org）。
        """
        paths: list[Path]
        if scope_filter == "project":
            paths = [self._kb_path(entity, "project")]
        elif scope_filter == "org":
            paths = [self._kb_path(entity, "org")]
        else:
            paths = self._kb_read_paths(entity)

        seen: set[str] = set()
        out: list[dict] = []
        for path in paths:
            for r in self._read_kb_records(path):
                rid = r.get("id")
                if not rid or rid in seen:
                    continue
                seen.add(rid)
                out.append(r)
        return out

    def get_kb_record(self, entity: str, kb_id: str, *, revision: int | None = None) -> dict | None:
        for r in self.list_kb(entity):
            if r.get("id") == kb_id:
                if revision is None:
                    return r
                from core.kb_history import read
                path = self._find_path_for_kb_id(entity, kb_id)
                return read(path, r, revision) if path else None
        return None

    def patch_derived(self, entity: str, kb_id: str, derived_patch: dict,
                         *, curator_run_id: str | None = None) -> dict | None:
        """更新 derived 段（不动 canonical / lifecycle）。同 v2 patch_derived 但走 v3 路径。"""
        from shared.lib.kb_schema import classify_field
        now = datetime.now(timezone.utc).isoformat()

        target_path = self._find_path_for_kb_id(entity, kb_id)
        if target_path is None:
            return None

        clean: dict[str, Any] = {}
        for k, v in derived_patch.items():
            seg = classify_field(entity, k)
            if seg in ("canonical", "lifecycle"):
                continue
            clean[k] = v
        clean["derived_at"] = now
        if curator_run_id:
            clean["derived_by_curator_run_id"] = curator_run_id

        with _kb_file_lock(target_path):
            records = self._read_kb_records(target_path)
            updated = None
            for i, r in enumerate(records):
                if r.get("id") == kb_id:
                    records[i] = {**r, **clean}
                    updated = records[i]
                    break
            if updated is None:
                return None
            self._write_kb_records(target_path, records)
            return updated

    def set_lifecycle_fields(self, entity: str, kb_id: str, fields: dict) -> dict | None:
        """直接写 lifecycle 段里的字段（不走 status 状态机）。

        与 `patch_derived` 对称：只收 lifecycle 段的字段，别的段一个都不碰 ——
        canonical 是内容本身，derived 是可重算的。`status` / `review_history` 不许走
        这里：它们有 `update_lifecycle` 那条带转换记账的路。
        """
        from shared.lib.kb_schema import classify_field

        clean = {k: v for k, v in fields.items()
                 if classify_field(entity, k) == "lifecycle"
                 and k not in ("status", "review_history")}
        unknown = sorted(set(fields) - set(clean))
        if unknown:
            raise ValueError(f"{entity} 的 lifecycle 段没有这些字段（或它们有自己的路）：{unknown}")
        target_path = self._find_path_for_kb_id(entity, kb_id)
        if target_path is None:
            return None
        with _kb_file_lock(target_path):
            records = self._read_kb_records(target_path)
            updated = None
            for i, r in enumerate(records):
                if r.get("id") == kb_id:
                    records[i] = {**r, **clean,
                                  "updated_at": datetime.now(timezone.utc).isoformat()}
                    updated = records[i]
                    break
            if updated is None:
                return None
            self._write_kb_records(target_path, records)
            return updated

    def update_lifecycle(self, entity: str, kb_id: str,
                            *, status_change: dict | None = None,
                            reasoning: str = "",
                            research_judgment: dict | None = None,
                            curator_run_id: str | None = None) -> dict | None:
        """更新 lifecycle（status / review_history 等）。"""
        from shared.lib.kb_schema import can_transition_claim_status, derive_status
        now = datetime.now(timezone.utc).isoformat()

        target_path = self._find_path_for_kb_id(entity, kb_id)
        if target_path is None:
            return None

        with _kb_file_lock(target_path):
            records = self._read_kb_records(target_path)
            updated = None
            for i, r in enumerate(records):
                if r.get("id") != kb_id:
                    continue

                if research_judgment is not None:
                    prior = r.get("research_judgment") or {}
                    if prior == research_judgment:
                        return r
                    if prior.get("version", 0) >= research_judgment["version"]:
                        raise ValueError("A different research judgment at this or a newer version is already recorded")
                    r["research_judgment"] = research_judgment
                expected_revision = (status_change or {}).get("expected_revision")
                if expected_revision is not None:
                    if type(expected_revision) is not int or expected_revision < 1:
                        raise ValueError("expected_revision must be a positive integer")
                    if r.get("revision") != expected_revision:
                        raise ValueError(
                            f"KB revision changed: expected {expected_revision}, current {r.get('revision')}"
                        )
                # v3.1 fix：confidence-only 更新（status_change 无 to_status）
                # 以前也会走转换校验，can_transition(from, None) 恒 False → 100% 抛错。
                to_s = (status_change or {}).get("to_status")
                if to_s is not None:
                    from_s = r.get("status", "open")
                    # 判决拆除（state:1584）：claim 状态机的「合法转换表」不再是
                    # 一道拒绝。转换本身连同 reasoning / evidence_ids / by_user_id /
                    # by_run_id 全部进 review_history，账不会假；「新证据能不能翻一条
                    # refuted / superseded」是科学判断，不是流程能拍的板（真实期刊
                    # 有 retraction-of-retraction）。表外的转换照放行、如实标
                    # `unusual_transition: true`，由 referee 终审读 review_history
                    # 判是非。工具层另有 validate_status_flip（空 reasoning /
                    # 缺证据）与 prereg 闸，这里删了不会裸奔。
                    unusual = (entity == "claims"
                               and not can_transition_claim_status(from_s, to_s))

                    try:
                        from core.identity import current_user_id
                        by_user = current_user_id()
                    except Exception:
                        by_user = "anonymous"
                    r["status"] = to_s
                    r["last_reviewed_at"] = now
                    entry = {
                        "from_status": from_s,
                        "to_status": to_s,
                        "reasoning": reasoning,
                        "by_run_id": self.run_id,
                        "by_user_id": by_user,
                        "by_curator_run_id": curator_run_id,
                        "at": now,
                    }
                    if research_judgment is not None:
                        entry["research_judgment"] = research_judgment
                    if unusual:
                        entry["unusual_transition"] = True
                    # v3.1：verdict 翻转的证据链接进 audit（validate_status_flip 强制）
                    ev = (status_change or {}).get("evidence_ids")
                    if ev:
                        entry["evidence_ids"] = list(ev)
                    if expected_revision is not None:
                        entry["reviewed_revision"] = expected_revision
                    # RFC 2026-08-18：取代关系是 lifecycle 事实，随翻转一起落
                    successor = (status_change or {}).get("superseded_by_claim_id")
                    if successor:
                        r["superseded_by_claim_id"] = str(successor)
                        entry["superseded_by_claim_id"] = str(successor)
                    r.setdefault("review_history", []).append(entry)

                # confidence override（如果传了）
                if "confidence" in (status_change or {}):
                    r["confidence"] = float(status_change["confidence"])
                    # re-derive status
                    if entity == "claims":
                        r["status"] = derive_status(r)

                r["updated_at"] = now
                records[i] = r
                updated = r
                break

            if updated is None:
                return None
            self._write_kb_records(target_path, records)
            return updated


# ── 文件锁 helper（模块级）──────────────────────────────────────────────────

import contextlib  # noqa: E402


@contextlib.contextmanager
def _kb_file_lock(path: Path):
    """跨进程文件锁：两个平台都真锁（`shared.lib.filelock`）。个人版里后端与
    worker 是两个进程、都写同一份 KB —— 「Windows 退化成 no-op」曾是静默数据竞争。"""
    with filelock.exclusive(path.with_suffix(path.suffix + ".lock")):
        yield
