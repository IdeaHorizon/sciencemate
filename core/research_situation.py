"""Bounded factual projections of the current request, obligations and evidence."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from core.prereg_commitments import ClosureTally, closure_tally
from shared.lib.artifact_policy import (
    carries_discharge_ledger,
    evidence_record_types,
    is_evidence_record,
)


@dataclass(frozen=True)
class EvidenceInventory:
    """盘上有多少证据 —— 按类型分，权威记录与支撑材料分开。"""

    #: 权威研究执行记录（experiment_log 等）：类型 -> 份数
    records: dict[str, int]
    #: 能勾账但非权威记录的支撑材料（clean_results 等）份数
    supporting: int
    #: KB 里带外部锚点（DOI/arXiv/PMID 等）的 claim 数
    anchored_claims: int
    observed: bool = True

    @property
    def record_total(self) -> int:
        return sum(self.records.values())

    @property
    def is_empty(self) -> bool:
        """No registered execution records; original materials may still exist."""
        return self.record_total == 0


@dataclass(frozen=True)
class ResearchSituation:
    """一次路由决策需要的全部机械事实。"""

    goal: str | None
    closure: ClosureTally | None
    evidence: EvidenceInventory
    research_state_path: str | None
    research_state_verdict: str | None
    #: 用户交来的文件有几份、放在哪个绝对目录里。
    #:
    #: 为什么这条也进"局面"：`user_files` hook 只在**首次或变化时**注入，而局面段是
    #: 每条用户消息前覆盖式重算的 —— 压缩掉一次注入之后，只有这里还记得盘上
    #: 有用户给的文件。一个模型忘掉用户传过文件，跟没传过没有区别。
    user_file_count: int | None = 0
    user_files_dir: str | None = None
    deliverable_target: dict[str, Any] | None = None
    user_file_unavailable: int = 0
    initial_request: str | None = None


def _evidence_inventory(state: Any) -> EvidenceInventory:
    """盘点证据 —— 类型性质查注册表，不认节点名也不写死类型名单。"""
    records: dict[str, int] = {}
    supporting = 0
    observed = True
    try:
        for artifact in state.list_artifacts() or []:
            artifact_type = str(artifact.get("type") or "")
            if is_evidence_record(artifact_type):
                records[artifact_type] = records.get(artifact_type, 0) + 1
            elif carries_discharge_ledger(artifact_type):
                supporting += 1
    except Exception:
        # Unknown inventory is not a scientific observation of absent evidence.
        observed = False

    return EvidenceInventory(
        records=records,
        supporting=supporting,
        anchored_claims=_anchored_claim_count(state),
        observed=observed,
    )


def _anchored_claim_count(state: Any) -> int:
    """KB 里带外部锚点的 claim 数 —— 取证类研究的"库存"就是它。

    只数带 sources 的：没有外部锚点的 claim 核验不了，计入库存会把"看着有货"
    和"真有货"混为一谈。
    """
    try:
        from core import api as harness_api

        project_id = getattr(state, "project_id", None)
        if not project_id:
            return 0
        claims = harness_api.kb_list("claims", project_id=project_id, limit=500)
    except Exception:
        return 0

    count = 0
    for claim in claims or []:
        if isinstance(claim, dict) and (claim.get("sources") or []):
            count += 1
    return count


def compute_situation(
    state: Any,
    *,
    research_state_path: str | None = None,
    research_state_verdict: str | None = None,
) -> ResearchSituation:
    """算出本轮路由需要的全部机械事实。

    `research_state_*` 由调用方传入（hook 那边已经解析过一次），避免同一份文件
    在一轮里被找两遍。
    """
    from core.research_intake import load_intake, session_human_requests

    goal = initial_request = None
    try:
        intake = None
        if getattr(state, "session_id", None):
            requests = session_human_requests(state)
            goal = " ".join(requests[-1]["text"].split()) if requests else None
            # A continuation may say only "continue". Keep the first human
            # brief in this session as background, never as a new instruction.
            first = next((r for r in requests[:-1] if r.get("source") == "user"), None)
            if first and first["text"] != requests[-1]["text"]:
                initial_request = first["text"].strip()
        else:
            intake = load_intake(getattr(state, "project_root", None))
        if isinstance(intake, dict):
            # 字段名以 `core.research_intake` 写入的那份为准：`original_text`
            # 加一条 `amendments` 修订链。**取修订链末尾**：用户后来说的话才是
            # 当前目标，拿原始那句去路由等于对着过期的意图做决策。
            #
            # ⚠️ 这里最初按猜的字段名写成 `text`，于是目标行永远是空的、注入里
            # 根本不出现 —— 而单测里我自己造的假数据也叫 `text`，绿得毫无意义。
            # 2026-08-19 真跑一次才现形。
            amendments = intake.get("amendments") or []
            latest = ""
            if isinstance(amendments, list) and amendments:
                last = amendments[-1]
                if isinstance(last, dict):
                    latest = str(last.get("text") or "")
            raw = (latest or str(intake.get("original_text") or "")).strip()
            goal = " ".join(raw.split()) or None
    except Exception:
        goal = None

    worktree = getattr(state, "project_worktree", None)
    user_files: list | None = []
    if worktree is not None:
        try:
            from core import materials

            user_files = materials.inventory(worktree, require_complete=True)
        except Exception:
            user_files = None

    raw_dt = getattr(state, "hook_state", {}).get("deliverable_target")
    deliverable_target = dict(raw_dt) if isinstance(raw_dt, dict) and raw_dt else None

    return ResearchSituation(
        goal=goal,
        initial_request=initial_request,
        closure=closure_tally(state),
        evidence=_evidence_inventory(state),
        research_state_path=research_state_path,
        research_state_verdict=research_state_verdict,
        user_file_count=len(user_files) if user_files is not None else None,
        user_file_unavailable=sum(not item.present for item in user_files or []),
        user_files_dir=(
            str(materials.materials_dir(worktree).resolve()) if user_files else None
        ),
        deliverable_target=deliverable_target,
    )


def manuscript_facts(state: Any) -> list[str]:
    """Report an opinion only against its actual manuscript and version."""
    worktree = getattr(state, "project_worktree", None)
    if not worktree:
        return []
    from core.artifact_delivery import submission_receipt_errors
    from core.ledger import workspace_store
    from core.paths import project_run_path
    from core.review_observations import manuscript_review_history, manuscript_review_status, review_status_text

    store = workspace_store(worktree)
    heads = store.heads()
    editions = [h for h in heads.values() if h.artifact_type == "manuscript"
                and h.produced_by_node_type == "writing"
                and not (h.metadata or {}).get("snapshot_for_run_id")]
    if not editions:
        return []
    history = manuscript_review_history(store, heads)
    lines = []
    for head in sorted(editions, key=lambda h: h.created_at, reverse=True)[:3]:
        observations = history.get((head.artifact_id, head.version, head.sha256), [])
        status = manuscript_review_status(head.metadata, observations)
        lines.append(f"- 稿件 {head.artifact_id} v{head.version}（{head.produced_by_run_id}）：{review_status_text(status)}。")
        # Restore the versioned reading entry even after all author tool
        # results have left the context. No working-file or quality claims.
        meta = head.metadata
        if not submission_receipt_errors(meta, head.sha256, head.produced_by_node_type):
            fields = ["pdf_path", "source_bundle_path", "author_notes_path", "known_gaps"]
            keys = [key for key in fields if meta.get(key)]
            pages = meta.get("pages")
            size = f"登记时 PDF 共 {pages} 页。" if meta.get("pdf_path") and type(pages) is int and pages > 0 else ""
            lines.append(f"- {size}同版正文用 read_artifact(artifact_id={json.dumps(head.artifact_id, ensure_ascii=False)}, "
                         f"version={head.version}) 核对。" + ("可另查 metadata_key：" + "、".join(keys) if keys else ""))
        previous = []
        for row in reversed(head.saves):
            if row["version"] >= head.version or row.get("produced_by_node_type") != "writing":
                continue
            pin = (head.artifact_id, row["version"], row.get("sha256"))
            opinion = manuscript_review_status(row.get("metadata") or {}, history.get(pin, []))
            if opinion in {"submitted", "partial_opinion"}:
                previous.append(f"v{row['version']}" + ("（部分核查）" if opinion == "partial_opinion" else ""))
                if len(previous) == 3:
                    break
        if previous:
            lines.append("- 最近有独审意见的旧稿：" + "、".join(previous) + "。旧稿意见仅覆盖对应版本。")
        author = project_run_path(state, head.produced_by_run_id)
        if not author:
            continue
        try:
            preview = json.loads((author / "writing_compiled_preview.json").read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(preview, dict) or preview.get("run_id") != head.produced_by_run_id:
            continue
        if preview.get("source_revision") and preview.get("previous_revision"):
            files = preview.get("changed_figure_files")
            if isinstance(files, list):
                lines.append(f"- 作者编译记录 {preview['previous_revision']} → {preview['source_revision']}，"
                             f"图文件改动 {len(files)} 项：" + json.dumps(files[:8], ensure_ascii=False))
    return lines


def render_situation_facts(situation: ResearchSituation) -> list[str]:
    """渲染成注入行。只有计数和单行摘要 —— 见模块文档的上下文约束。"""
    lines: list[str] = []

    if situation.initial_request:
        original = situation.initial_request
        # Do not quote a truncated instruction that may omit a qualification.
        background = (json.dumps(original, ensure_ascii=False) if len(original) <= 480
                      else "较长，请回看本会话首条用户原话")
        lines.append(f"- 本会话最初委托（背景，以后续修订为准，不新增授权）：{background}")

    if situation.goal:
        goal = situation.goal
        if len(goal) > 120:
            goal = goal[:117].rstrip() + "…"
        lines.append(f"- 🎯 本轮用户委托：{goal}")

    dt = situation.deliverable_target
    if isinstance(dt, dict) and dt.get("kind"):
        kind_labels = {
            "research_paper": "完整研究论文",
            "research_report": "独立研究报告",
            "brief": "简报/摘要",
            "unspecified": "未指定体裁",
        }
        kind = str(dt.get("kind"))
        label = kind_labels.get(kind, kind)
        venue = f"；目标期刊/会议：{dt['target_venue']}" if dt.get("target_venue") else ""
        source = f"；来源：{dt['source']}" if dt.get("source") else ""
        lines.append(f"- 📄 项目交付目标：{label}{venue}{source}")

    closure = situation.closure
    if closure is not None:
        detail = f"- 📊 承诺账：{closure.fulfilled}/{closure.total} 条已兑现"
        if closure.degraded:
            detail += f"，其中 {closure.degraded} 条为定性降级，不能当作实测"
        if closure.open_total:
            detail += (
                f"；还欠 {closure.open_total} 条"
                f"（数值条 {closure.open_numeric} / 陈述条 {closure.open_statement}）"
            )
        elif not closure.degraded:
            detail += "（全部兑现）"
        lines.append(detail)
        for label, items in (
            ("仍待核对", closure.open_items),
            ("降级条目", closure.degraded_items),
        ):
            for item in items[:2]:
                description = item if len(item) <= 180 else "条目较长，请查冻结预注册和对应记录"
                lines.append(f"  - {label}：{description}")
    if situation.user_file_count is None:
        lines.append("- 材料清单读取失败，本次登记情况未知。")
    elif situation.user_file_count and situation.user_files_dir:
        unavailable = (f"，其中 {situation.user_file_unavailable} 份原件在本工作区不可见"
                       if situation.user_file_unavailable else "")
        lines.append(
            f"- 📎 用户交来 {situation.user_file_count} 份文件，登记目录"
            f" `{situation.user_files_dir}`{unavailable}。登记不代表已复核。"
        )

    evidence = situation.evidence
    if not evidence.observed:
        lines.append("- 已登记执行记录的盘点未完成，数量未知；原始材料未纳入本次盘点。")
    elif evidence.is_empty:
        lines.append(
            "- 📭 已登记研究执行记录 **0 份**"
            f"（支撑材料 {evidence.supporting} 份，带锚点 claim {evidence.anchored_claims} 条）。"
            "该计数不代表用户材料、数据或源码缺失。"
        )
    else:
        summary = "、".join(
            f"{name} × {count}" for name, count in sorted(evidence.records.items())
        )
        lines.append(
            f"- 📚 证据库存：{summary}"
            f"；支撑材料 {evidence.supporting} 份，带锚点 claim {evidence.anchored_claims} 条"
        )

    return lines


def research_under_way(state: Any) -> bool:
    """这个项目里有没有一段**已经开始的研究** —— 连续档只续这个。

    ## 为什么要问

    连续档的意思是「目标我给过了，别停下来问，一直跑完」。它续的是用户给过的
    目标；项目里还什么都没有的时候，没有东西可续。

    2026-10-30 node20（0.5.9 个人版）：新项目、`--continuous`、开场一句「你好」。
    调度器自己判断出该先问用户想研究什么，于是用 `request_human_input` 问了 ——
    框架按它自己给的推荐项代答成「硬碳/多孔碳负极储钠机理」，它就替用户开了题。
    之后 hypothesis 被 REVISE 了十轮、三个小时，一次实验没跑；reviewer 第一轮就
    指出「权威用户原始输入只有『你好』两个字」。代答说清了「不是用户选的」，
    可**研究什么**这一问本来就不该有人替用户答。

    ## 判据：只看盘上的事实，不读用户那句话的意思

    任一成立即「已开始」：

      · 有 research_state（开题落过盘，`import_artifact` 进来的也算）；
      · 有收尾 flow 挂着；
      · 本项目跑过（或正在跑）任何**非系统**节点 —— 服务节点也算：用户只要
        一次调研，那也是用户给的活。

    系统节点（`_curator` 的 dreaming、`_reviewer`）不算：新项目一启动就会在后台
    dream，那不是谁给的目标。身份读不出来的在飞 run 也不算 —— 刚起的 dreaming
    在写下首行之前就是这个样子。

    「用户那句话算不算目标」是语义判断，框架不做：用户说了目标，调度器在那一轮
    里就会起节点，之后这里自然为真；没说，就等用户说。

    判不出来（读盘异常）按「已开始」算：这道判据只该拦住「确实什么都没有」的
    项目，不该因为一次读盘失败把正在跑的研究停下来。
    """
    try:
        if (getattr(state, "hook_state", None) or {}).get("pending_post_node_flow"):
            return True
        root = getattr(state, "root", None)
        if root is not None:
            from core import run_history

            runs = run_history.load_runs(
                root.parent, scope_state=state, project_id=getattr(state, "project_id", None),
                exclude_run_id=getattr(state, "run_id", None),
                include_in_flight=True)
            if any(r.node_type and not r.is_system_node for r in runs):
                return True
        from core.loop_hooks_builtin import _latest_research_state

        research_state_path, _record = _latest_research_state(state)
        return research_state_path is not None
    except Exception:
        return True


def known_evidence_record_types() -> tuple[str, ...]:
    """转发注册表 —— 让调度器侧的报错文案能列出合法类型，不必自己维护名单。"""
    return evidence_record_types()
