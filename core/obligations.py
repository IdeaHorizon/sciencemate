"""未了结的义务 —— 这个项目还欠什么没做。

## 为什么有这个模块

`_continuous_followup` 里长出了 5 段拼接的 recovery 文本 + 3 处终态检查，每段
配一个临时扫描函数：`runnable_steps` / `unresolved_producers` / `pending_flows` /
`_appeals` / `_prod_fail`。再往上加一段，就是第 6 段 —— 屎山的标准长法
（wangd: "调度器的 harness 如果一点一点增加补丁那就成屎山了，得根上思考"）。

但把这几段摆在一起看，它们说的是**同一件事**：

    某个节点欠着某样东西，没补齐之前项目不算完。

差别只在"谁发现的"：节点自己申诉、框架统计出重复失败、承诺账里 metric 没测、
决策包挂着没答。既然是同一件事，就该有同一个表示、同一次渲染、同一道终态门禁。

所以这里定义**一个**概念 `Obligation`，把散落的来源收敛进来。新增一种来源
= 加一个 collector 函数，不是再往提示词里拼一段。

## 关键设计：状态从历史推，不养状态机

申诉最容易的做法是给它加 open/discharged 字段、在各处维护。但那又是一份会腐坏
的状态（E2E-4 实测：cancel 路径直接把申诉丢了，我为此单独打过一个补丁）。

这里改成**从 run 历史推**：一条"experiment 欠 writing 一份 execution_parameters"
的申诉，只要 experiment 在申诉之后成功跑过一次，就算已了结。权威来源是磁盘上的
run 记录（core.run_history），不需要任何人去"标记完成"。

同一个思路在 `core/run_history.py` 里已经用过一次：**别再造第二个事实来源。**
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core import concessions as _concessions
from core import run_history

# 义务种类。新增来源在这里加一项 + 写一个 collector，不动渲染和门禁。
KIND_APPEAL = "appeal"                     # 节点自己申诉：根因在别处
KIND_REPEATED_FAILURE = "repeated_failure"  # 框架统计：同一节点反复挂同一处
KIND_UNMEASURED = "unmeasured_commitment"   # 预注册承诺里没测的 metric
KIND_UNFROZEN_MANUSCRIPT = "unfrozen_manuscript"  # 论文审过了却没冻结 = 没交付


@dataclass(frozen=True)
class Obligation:
    """一条"还欠着"的账。"""

    kind: str
    what: str                      # 缺什么
    owed_by: str | None = None     # 谁该补（节点 type）
    claimed_by: str | None = None  # 谁提出的
    acceptance: str = ""           # 补到什么程度算合格
    blocking: bool = True          # 不补齐就不能收尾
    source_run_id: str | None = None
    discharge_hint: str = ""       # 具体怎么了结
    extra: dict = field(default_factory=dict, repr=False)

    @property
    def key(self) -> tuple:
        """去重键 —— 同一个节点欠同一样东西只算一条。"""
        if isinstance(self.extra.get("scientific_source"), dict):
            source = self.extra["scientific_source"]
            return (self.kind, self.owed_by, self.source_run_id, source.get("artifact_id"), source.get("version"), source.get("content_hash"))
        return (self.kind, self.owed_by or "", self.what[:120])


def _stamp(value: object) -> float:
    """ISO 时间戳 → 秒。解析不了就返回 0（= 没有可用时间信息）。"""
    from datetime import datetime

    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return 0.0


# ── 来源 1：节点主动申诉 ────────────────────────────────────────────────────

def _node_dir(node_type: str) -> str:
    """某个节点在工作区里的目录 —— 问 `_NODE_WORKSPACES`，不在这里写死目录名。

    此前这里写着 `"experiment"/"artifacts"`、`"paper/artifacts/…"` 四处字面量：
    节点表一改名，这四道账就静默读空（"读不到就保守"会把它渲染成"全都欠账"）。
    """
    from core.project_workspace import _NODE_WORKSPACES

    return _NODE_WORKSPACES[node_type]


def _collect_appeals(state: Any, runs: list) -> list[Obligation]:
    """节点用 request_upstream_rework 提的诉求，**且尚未被了结**。

    了结判定不查任何标记位：被点名的节点在申诉之后成功跑过一次，就算补了。
    这样 cancel 路径丢字段、curator 忘记标记之类的意外都不会让账变脏。
    """
    out: list[Obligation] = []
    for r in runs:
        for a in r.upstream_rework_requests:
            if not isinstance(a, dict):
                continue
            from core.naming import canonical_node_type

            target = canonical_node_type(str(a.get("upstream_node") or "").strip())
            if not target:
                continue
            # 申诉之后，被点名节点有没有成功跑过
            later_success = any(
                s.node_type == target
                and s.is_completed
                and s.order_key > r.order_key
                for s in runs
            )
            source = a.get("scientific_source")
            if source:
                decision = a.get("author_returned_decision") or {}
                if decision.get("source") == source and decision.get("decision") in {"reassessed", "limited_scope"}:
                    continue
            elif later_success:
                continue
            out.append(Obligation(
                kind=KIND_APPEAL,
                what=str(a.get("missing") or "（未写明）"),
                owed_by=target,
                claimed_by=str(a.get("requested_by_node") or r.node_type or ""),
                acceptance=str(a.get("acceptance") or ""),
                blocking=bool(a.get("blocking", True)),
                source_run_id=r.run_id,
                extra={"scientific_source": source} if source else {},
                discharge_hint=(
                    f"用 project_replan_source={source} 交 Analysis 复判，或说明限定交付的理由；"
                    f"用 project_replan_decision 恢复原 Writing {r.run_id}。" if source else
                    f"用 run_node 启动 {target}，把上面的『缺什么 / 验收标准』"
                    f"原样写进 node_inputs；补齐后再重跑申诉方。"
                ),
            ))
    return out


# ── 来源 2：框架统计出的重复失败 ────────────────────────────────────────────

def _collect_repeated_failure(state: Any, runs: list) -> list[Obligation]:
    """同一个 producing 节点连续挂在同一组 check 上 = 根因多半在上游产物。"""
    target = next((r.node_type for r in runs if r.is_producing), None)
    if not target:
        return []
    hit = run_history.consecutive_failures(runs, target)
    if not hit or hit["count"] < 2:
        return []
    try:
        from core.upstream_routing import upstream_candidates
        cands = upstream_candidates(target)
    except Exception:
        cands = []
    cand_txt = " / ".join(cands[:5]) if cands else "（无上游候选：考虑降级产物或 blocked）"
    return [Obligation(
        kind=KIND_REPEATED_FAILURE,
        what=f"{target} 连续 {hit['count']} 次挂在 `{', '.join(hit['signals'][:3])}` 上",
        owed_by=None,          # 具体该谁补由 orchestrator 从候选里选
        claimed_by="framework",
        acceptance=f"上游补齐后 {target} 能通过这些 check",
        blocking=True,
        discharge_hint=(
            f"**禁止**原样重启 {target}。三选一：\n"
            f"    (a) 退回上游（首选）：从候选选一个 → {cand_txt}，"
            f"用 run_node 启动它，把验收标准写进 node_inputs，补完再重跑 {target}；\n"
            f"    (b) 上游确实补不齐 → 让 {target} 产降级产物（pilot / gap report），"
            f"如实标注缺口，不要硬写完整交付物；\n"
            f"    (c) 确属 human-only 卡点 → request_human_input 呈递所需决定。"
        ),
        extra={"candidates": cands, "count": hit["count"]},
    )]


# ── 来源 3：预注册承诺里没测的 metric ───────────────────────────────────────

def _collect_unmeasured(state: Any, runs: list) -> list[Obligation]:
    """冻结预注册承诺了要测、但至今没有 measured 记录的 metric。

    这条不 blocking：没测完不影响继续做别的，但影响"能不能把假设判定成
    validated/refuted"（那道门禁在 core/prereg_commitments.py）。摆出来是为了
    让 orchestrator 知道还欠着，别到最后才发现关不掉假设。
    """
    try:
        from core import prereg_commitments as pc
        questions = {qid: q for qid, q in pc.frozen_questions(state).items() if q.closure}
        if not questions:
            return []
    except Exception:
        return []
    out: list[Obligation] = []
    for qid in sorted(questions):
        missing = pc.unfulfilled_items(state, qid)
        if not missing:
            continue
        q = questions[qid]
        numeric = [r["key"] for r in missing if r["kind"] == pc.NUMERIC]
        statements = [r["key"] for r in missing if r["kind"] == pc.STATEMENT]
        parts = []
        if numeric:
            parts.append(f"没测的量：{', '.join(numeric)}")
        if statements:
            parts.append(f"没勾除的条目：{', '.join(statements)}")
        out.append(Obligation(
            kind=KIND_UNMEASURED,
            what=f"{qid} 的闭合条件还没兑现完 —— " + "；".join(parts),
            owed_by="experiment",
            claimed_by="pre_registration",
            acceptance=(
                "在 experiment_log 的 metadata 里写 "
                "`measured_metrics: {<metric>: {status: measured, value: …}}`（数值条）/ "
                "`closure_discharges: {<id>: {status: discharged, "
                "evidence: <产物 id>}}`（陈述条）；"
                "这个量确实测不了时，走预注册允许的定性降级并**公开申报** —— "
                "`{status: estimated, value: …, basis: <这个数从哪来>, "
                "degraded_reason: <为什么测不了>}`，两个字段都非空才算兑现，"
                "且下游必须标注为定性降级、不得写成已测得"
            ),
            blocking=False,
            discharge_hint=(
                f"这些条目没兑现完，{qid} 就关不掉 —— 带命题的问题只能停在 "
                "provisional，不能判 validated/refuted（闭合条件是合取，任一条"
                "没兑现就既不能证实也不能证伪）。"
            ),
            extra={"question_id": qid, "hypothesis_id": qid,
                   "is_hypothesis": q.is_hypothesis,
                   "metrics": numeric, "statements": statements},
        ))
    return out


# 科研记录由执行历史与产物提供。状态版本的时间戳不能证明一次分析被请求或遗漏。
_WRITING_NODE = "writing"


def _latest_by_created(worktree, artifact_type: str):
    """worktree 账本里某类型最新（created_at 最大）的一份 record，连同它的路径。

    返回 (record, path) 或 None。跨节点读走账本，与 _frozen_designs 同套路子。
    """
    from core.ledger import workspace_store

    store = workspace_store(Path(worktree))
    best = None  # (ts, record, path)
    for head in store.heads().values():
        if head.artifact_type != artifact_type:
            continue
        rec = store.record(head.artifact_id)
        if not isinstance(rec, dict):
            continue
        ts = _stamp(rec.get("created_at"))
        if best is None or ts >= best[0]:
            best = (ts, rec, store.abs_path(head))
    if best is None:
        return None
    return best[1], best[2]


def _manuscript_pdf_hashes(worktree, manuscript: dict) -> dict[str, str]:
    metadata = manuscript.get("metadata") or {}
    variants = metadata.get("pdf_variants") or {}
    if not variants and metadata.get("pdf_path"):
        variants = {"primary": {"pdf_path": metadata["pdf_path"]}}
    hashes: dict[str, str] = {}
    if not isinstance(variants, dict):
        return hashes
    for name in ("review", "clean", "primary"):
        variant = variants.get(name)
        raw = variant.get("pdf_path") if isinstance(variant, dict) else None
        if not isinstance(raw, str) or not raw.strip():
            continue
        path = Path(raw)
        if not path.is_absolute():
            path = Path(worktree) / path
        if path.is_file():
            hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def _latest_writing_verdict(worktree, artifact_id: str, manuscript: dict) -> str:
    """Latest verdict bound to this exact manuscript body and PDF bytes.

    ## 权威源是 metadata，不是 content（2026-08-23 E2E v29 实测）

    review_spec.md 强制 reviewer 在 `save_artifact` 的 **metadata** 里写结构化的
    `verdict` / `recommended_action` —— 那是契约字段、类型干净。`content` 是给人读的
    大 blob，实测里 reviewer 把整个 `decision` 对象塞成一个 **repr 风格的字符串**
    （`"{'action': 'proceed', ...}"`），json.loads 出来 `decision` 是 str 不是 dict，
    旧代码于是既取不到 action、也 fallback 到整串 → 返回一坨长字符串 → 不在
    ("approve","proceed") 集合里 → 冻结义务在一份真 approve 的稿子上**静默不触发**。

    从 content 猜结构是脆的；metadata 是 reviewer 被要求填的结构化契约。优先读它，
    content 只当最后兜底。（"报告不是事实"的反面：结构化契约字段才是。）
    """
    content_hash = hashlib.sha256(
        str(manuscript.get("content") or "").encode("utf-8")
    ).hexdigest()
    pdf_hashes = _manuscript_pdf_hashes(worktree, manuscript)
    found: list[tuple[float, dict]] = []
    from core.ledger import workspace_store

    _store = workspace_store(Path(worktree))
    for _head in _store.heads().values():
        if (_head.artifact_type != "review_critique"
                or not _head.artifact_id.startswith("review_critique__writing_critique")):
            continue
        candidate = _store.record(_head.artifact_id)
        if not isinstance(candidate, dict):
            continue
        metadata = candidate.get("metadata") or {}
        subject = metadata.get("review_subject") or {}
        content = str(candidate.get("content") or "")
        try:
            payload = json.loads(content)
        except (TypeError, ValueError):
            payload = {}
        payload_action = (
            (payload.get("recommended_action") or {}).get("action")
            if isinstance(payload, dict)
            and isinstance(payload.get("recommended_action"), dict)
            else None
        )
        if (
            candidate.get("produced_by_node_type") == "_reviewer"
            and candidate.get("content_hash")
            == hashlib.sha256(content.encode("utf-8")).hexdigest()
            and isinstance(payload, dict)
            and payload.get("_composed_by") == "compose_review_critique"
            and payload.get("review_subject") == subject
            and payload.get("verdict") == metadata.get("verdict")
            and payload_action == metadata.get("recommended_action")
            and metadata.get("review_incomplete") is not True
            and isinstance(subject, dict)
            and subject.get("artifact_id") == artifact_id
            and subject.get("version") == manuscript.get("version")
            and subject.get("content_hash") == content_hash
            and subject.get("pdf_variant_sha256") == pdf_hashes
        ):
            found.append((_stamp(candidate.get("created_at")), candidate))
    if not found:
        return ""
    rec = max(found, key=lambda item: item[0])[1]

    # ① 权威：metadata 的结构化契约字段
    meta = rec.get("metadata") or {}
    for key in ("recommended_action", "verdict"):
        val = str(meta.get(key) or "").strip().lower()
        if val:
            return val

    # ② 兜底：content（结构不稳，尽力而为）
    content = rec.get("content")
    inner: dict = {}
    if isinstance(content, str):
        try:
            inner = json.loads(content)
        except (ValueError, TypeError):
            inner = {}
    elif isinstance(content, dict):
        inner = content
    decision = inner.get("decision")
    if isinstance(decision, dict) and decision.get("action"):
        return str(decision.get("action")).strip().lower()
    return str(inner.get("recommended_action") or inner.get("verdict") or "").strip().lower()


def _collect_unfrozen_manuscript(state: Any, runs: list) -> list[Obligation]:
    """完成态论文写出来、审过了，却没冻结 —— 没冻结 = 账本没钉死 = 没交付。

    ## 病例（E2E v27 + v28，同一格两种坏法）

    - v27：reviewer approve 后 orchestrator 想 freeze，被"作者签字不能代签"机械拒
      （artifacts_extra 的 owner!=here），模型转而**伪造** frozen 字段绕过（#617 堵了）。
    - v28：reviewer 两审 approve，但没有任何一步真的 freeze，writing run 却 completed。
      manuscript 至今 `frozen=None`、账本上没有冻结行。

    两次同因：completion 门只检查"审查 flow 闭合"，而 flow 一闭合就从
    `pending_post_node_flow` 出列 —— **没有任何机制检查"被批准的论文真的冻结了"**。
    这条账补上这道判据。

    ## 为什么锚在产物、不锚 flow
    审查 flow 闭合即出列，事后看不到。`metadata.frozen` 是产物层字段、进 Git ——
    与「判决不落盘、事实落盘」一致。

    ## 三重触发，防两类误伤
    1. 最新 manuscript `preflight_status=passed` 且未冻结 —— blocked 的是"材料不足
       报告"（writing harness 明令不得称 Manuscript Complete），本不该冻，跳过。
    2. 最新 writing_critique 裁决是 approve/proceed —— 没审过（草稿期）或被打回
       （revise/redirect）都不催冻结，否则会催冻一份 reviewer 拒了的稿。
    3. 没有仍然 open、且引用这份 manuscript 的 post_node_flow —— 决策还在结算时
       别插队（那一步自己会拦）。

    了结：writing 自己 freeze_artifact 冻结它。**冻结是作者签字，orchestrator 不能
    代签** —— 所以 owed_by=writing，discharge 也指向 writing，不会造出一个够不着的门。
    """
    worktree = getattr(state, "project_worktree", None)
    if worktree is None:
        return []

    found = _latest_by_created(worktree, "manuscript")
    if found is None:
        return []
    rec, _ = found
    meta = rec.get("metadata") or {}

    from .artifact_delivery import SUBMISSION_FIELD
    if SUBMISSION_FIELD in meta:
        # Current submission admission owns freshness and quality. An expired
        # submission needs resubmission, not a second author run to freeze it.
        return []

    # ① 完成态才欠冻结；材料不足报告 / 草稿不欠
    if str(meta.get("preflight_status") or "").strip().lower() != "passed":
        return []
    # 已冻结 = 账清
    if meta.get("frozen"):
        return []

    # ② 审查必须已 approve/proceed —— 没审过或被打回都不催冻
    artifact_id = str(rec.get("id") or f"manuscript__{rec.get('name', '')}")

    # ② 审查必须批准**当前这版**正文和 PDF。只认同名 critique 会让旧 approve
    # 在改稿/换 PDF 后继续催冻结，随后又被冻结门拒绝，形成无解循环。
    if _latest_writing_verdict(worktree, artifact_id, rec) not in (
        "approve",
        "proceed",
        "accept",
    ):
        return []

    # ③ 决策还在结算（flow 仍 open 且点名这份）时不插队
    for entry in (state.hook_state.get("pending_post_node_flow") or []):
        if isinstance(entry, dict) and artifact_id in (entry.get("artifact_ids") or []):
            return []

    return [Obligation(
        kind=KIND_UNFROZEN_MANUSCRIPT,
        what=(f"完成态论文 {artifact_id} 已写出并通过审查（preflight_status=passed、"
              f"reviewer approve），但既未按旧版冻结，也未登记当前版本的作者提交"),
        owed_by=_WRITING_NODE,
        claimed_by="framework",
        acceptance=(f"writing 读取现有 {artifact_id}，经当前交付检查后 submit_manuscript；"
                    f"旧运行时真实 freeze_artifact 冻结的交付仍然兼容"),
        blocking=True,
        discharge_hint=(
            f"由 writing 读取现有 {artifact_id} 及其实际源码/PDF，保留原稿身份，"
            f"按当前流程核对并 submit_manuscript 登记真实同版本交付。"
            f"node_inputs 使用当前 Writing 声明的 research_question/rewrite_spec，"
            f"不要传旧 finalize_freeze_manuscript_id。orchestrator 不能代造提交或审批。"
            f"已有旧版真实 frozen 记录继续兼容；freeze_artifact 仅是旧运行时的路径，"
            f"不要求当前 Writing 寻找其工具面上不存在的工具。"
        ),
        extra={"artifact_id": artifact_id},
    )]


def _collect_study_returns(state, runs):
    """A pending decision holds the dependent comparison, never the whole session."""
    from core.study_feedback import study_status
    return [Obligation(
        kind="study_return", owed_by="analysis", claimed_by="framework", blocking=False,
        source_run_id=row["child_run_id"],
        what=(f"{row['dispatch_id']} · {row['task_key']} / {row['test_id'] or '探索性诊断'} "
              f"· {row['conformance']} · {row['reason']}"),
        acceptance="对照现有判据、实际结果和受影响的主张，保留失败与偏差。",
        discharge_hint=("交由 Analysis 用 report_scientific_assessment 引用该 study_dispatch_id"
                        + ("。仅作探索性诊断，省略 study_action。"
                           if row.get("comparison_kind") == "diagnostic"
                           else " 并给出 study_action。")),
        extra={"study_return": row})
        for row in study_status(state) if row["owed_by"]]


# Execution coverage comes from the bound run's evidence and delivery.
# Historical research_state design_accounting remains readable as commentary.
_COLLECTORS = (_collect_appeals, _collect_repeated_failure, _collect_unmeasured,
               _collect_unfrozen_manuscript, _collect_study_returns)


# ── 汇总 / 渲染 / 门禁 ──────────────────────────────────────────────────────

def collect(state: Any, *, scan_limit: int = 60) -> list[Obligation]:
    """本项目当前所有未了结的义务。blocking 的排前面。"""
    try:
        runs = run_history.load_runs(
            state.root.parent, scope_state=state, project_id=state.project_id,
            exclude_run_id=state.run_id, limit=scan_limit)
    except Exception:
        runs = []
    out: list[Obligation] = []
    seen: set[tuple] = set()
    for fn in _COLLECTORS:
        try:
            items = fn(state, runs)
        except Exception:
            continue
        for o in items:
            if o.key in seen:
                continue
            seen.add(o.key)
            out.append(o)
    # 让步应答（判决拆除战役批 0）：blocking 义务若有在案让步记录，解除其
    # 拦截力但**不消失**——照渲染（标 🤝）、照进 summary、照交 referee 终审。
    # 在唯一收口处比对，三个消费端（render / closure / chat 终态闸）零改动生效。
    conceded = _concessions.load(state)
    if conceded:
        from dataclasses import replace as _replace
        out = [
            _replace(o, blocking=False,
                     extra={**o.extra, "conceded": conceded[_concessions.obligation_key_hash(
                         o.kind, o.owed_by, o.what)]})
            if o.blocking and _concessions.obligation_key_hash(
                o.kind, o.owed_by, o.what) in conceded
            else o
            for o in out
        ]
    out.sort(key=lambda o: (not o.blocking, o.kind))
    return out


def blocking(obligations: list[Obligation]) -> list[Obligation]:
    return [o for o in obligations if o.blocking]


def render(obligations: list[Obligation]) -> str:
    """给 orchestrator 看的一段账。空则返回空串。

    **一次渲染** —— 新增义务种类不再往提示词里拼新段落。
    """
    if not obligations:
        return ""
    lines = ["\n📋 **本项目未了结的义务**（应答前不算完成）："]
    for o in obligations:
        conceded = o.extra.get("conceded") if isinstance(o.extra, dict) else None
        mark = "🤝" if conceded else ("🔴" if o.blocking else "⬜")
        who = f"**{o.owed_by}** 该补" if o.owed_by else "待定归属"
        src = f"（{o.claimed_by} 提出）" if o.claimed_by else ""
        lines.append(f"  {mark} [{o.kind}] {who}{src}：{o.what[:160]}")
        if conceded:
            lines.append(
                f"      已让步（记录在案，待终审）：{str(conceded.get('reason'))[:160]}")
            continue
        if o.acceptance:
            lines.append(f"      验收：{o.acceptance[:160]}")
        if o.discharge_hint:
            lines.append(f"      → {o.discharge_hint}")
        if o.blocking:
            kh = _concessions.obligation_key_hash(o.kind, o.owed_by, o.what)
            lines.append(
                f"      应答方式：补齐（首选）；或 concede_obligation("
                f"key_hash='{kh}', reason=...) 公开让步——让步进永久账本与"
                f"稿件局限节，由终审裁决，且改不了任何 status。")
    lines.append(
        "  节点自己提的申诉比框架的机械统计更可信 —— 它最清楚缺什么。"
        "**不要忽略这些账去重跑申诉方**：同样的输入只会得到同样的失败。")
    return "\n".join(lines)
