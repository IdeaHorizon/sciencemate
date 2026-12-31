"""research_state —— Analysis 节点持有的、版本化的研究状态。

v2.1 拓扑把 hypothesis 升格成 **Analysis**：它不再只是"开头出一份 prereg"，
而是研究计划的持续维护者 + 实验证据的科学裁决者。承载这个职责的是一份
**版本化 artifact**：每一轮 Analysis 出一个新版本，父子成链，改动必须写
理由，假说状态变化必须挂证据。

为什么必须是工具而不是 prompt 约定
-----------------------------------
"每轮都要更新研究状态、不许把上一轮的假说悄悄丢掉、状态从 active 变
supported/refuted 必须给证据" —— 这三句话写进 prompt 属于**倡议**。
E2E 反复证明 prompt 里的"必须"不是机制（hypothesis 的 validate 在 prompt
里写了三遍、56 次工具调用一次没调）。所以判据全部落在这里，机械执行：

1. **版本号由工具算**，不由模型报。模型报的版本号只会错。
2. **父版本里的假说不得凭空消失**。要放弃就显式改成 refuted /
   inconclusive / withdrawn 并给理由，不能从列表里删掉。这是"任务退化"
   在时间维度上的对应物：单轮里靠 must_cover 挡，跨轮里靠这条挡。
3. **active → supported / refuted 必须挂证据**（experiment 产物 id 或
   run id）。没有证据的裁决就是换个地方拍脑袋。
4. **冻结 prereg 里的假说必须全部在册**。prereg 冻结机制管的是"协议不可
   改"，这条管的是"协议不可无视" —— 冻结之后把假说从研究状态里抹掉，
   等价于绕过冻结。**冻结条目的撤回必须写 withdrawn_reason**（S4：预注册
   偏离必须申报）。
5. verdict 只能取四个值之一。

以上是账真与契约（B/C），仍 fail-loud（status=error + 明确缺什么）。
change_reason / 未冻结条目的撤回理由 / ready_candidate 带未裁决条目——
这三条自 2026-08-31 判决拆除批 3w 起**降格为 advisory**：照写入，未过项
如实记进 metadata.advisories 随版本走，reviewer/referee 终审。
"""
from __future__ import annotations

import json
import re
from typing import Any

from core import research_issues
from core.scientific_questions import QUESTION_SCHEMA
from core.scientific_questions import problems as observation_problems
from core.state import State
from core.tool_registry import ToolDefinition, register_tool

ARTIFACT_TYPE = "research_state"

VERDICTS = ("continue", "pivot", "ready_candidate", "abort")

#: 活跃 = 还没裁决；其余三个是终态裁决；withdrawn 是"人为撤回"的显式出口。
ACTIVE_STATUSES = frozenset({"active"})
RESOLVED_STATUSES = frozenset({"supported", "refuted", "inconclusive"})
STATUSES = frozenset(ACTIVE_STATUSES | RESOLVED_STATUSES | {"withdrawn"})

#: 需要证据才能进入的状态。inconclusive 不要求 —— "做了但没结论"本身
#: 常常正是"证据不足"，强行要求证据会逼出编造。
EVIDENCE_REQUIRED_STATUSES = frozenset({"supported", "refuted"})

_HYPOTHESIS_ID_RE = re.compile(r"\b(H\d+)\b")


# ── 读取既有版本 ──────────────────────────────────────────────────────


#: 单一身份的 name（RFC 2026-08-18）：research_state 是**一个** artifact 身份，
#: 版本由 save_artifact 的版本原语维护 —— 不再用 `name="v{N}"` 造出一个文件
#: 一版的碎片（那是与 prereg 换名碎裂同型的第二套版本习语）。
CANONICAL_NAME = "research_state"
CANONICAL_ID = f"{ARTIFACT_TYPE}__{CANONICAL_NAME}"


def load_versions(state: State) -> list[tuple[int, dict[str, Any]]]:
    """按版本号升序返回 (version, artifact record)。

    读取转发唯一实现 `core/research_state_reader`（一个问题一个真相源 ——
    obligations / verdict_authority / 简报 / 本节点此前各有一份会分叉的抄件）。
    未绑 worktree 的 run（fixture / 单测）退回本 run 的 artifacts 扫描。
    """
    from core import research_state_reader as _rs

    return _rs.versions_for_state(state)


def current_state(state: State) -> dict[str, Any] | None:
    if worktree := getattr(state, "project_worktree", None):
        from core.research_state_reader import latest

        found = latest(worktree, state=state)
        return found[1] if found else None
    versions = load_versions(state)
    if research_issues.enabled(state):
        versions = research_issues.scoped_versions(state, versions)
    return versions[-1][1] if versions else None


def _meta(record: dict[str, Any] | None) -> dict[str, Any]:
    if not record:
        return {}
    meta = record.get("metadata")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except json.JSONDecodeError:
            return {}
    return meta if isinstance(meta, dict) else {}


def _hypothesis_map(meta: dict[str, Any]) -> dict[str, dict[str, Any]]:
    rows = meta.get("hypotheses")
    out: dict[str, dict[str, Any]] = {}
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and str(row.get("id") or "").strip():
                out[str(row["id"]).strip()] = row
    return out


# ── 冻结 prereg 里的假说 id ────────────────────────────────────────────


def frozen_prereg_hypothesis_ids(state: State) -> set[str]:
    """Read the inventory for historical reports. Research updates use their own selected version."""
    result = set()
    for item in state.list_artifacts("pre_registration"):
        record = state.latest_frozen_artifact(item["id"])
        if record:
            result.update(protocol_question_ids(record))
    return result


def protocol_question_ids(record: dict) -> set[str]:
    from core.prereg_commitments import declared_question_ids

    # Historical reports can still surface legacy mentions outside a declaration.
    return declared_question_ids(record) or set(
        _HYPOTHESIS_ID_RE.findall(record.get("content") or "")
    )


# ── 校验 ──────────────────────────────────────────────────────────────


def validate_update(
    *,
    parent_meta: dict[str, Any] | None,
    hypotheses: list[dict[str, Any]],
    verdict: str,
    change_reason: str,
    frozen_ids: set[str],
) -> tuple[list[str], list[str]]:
    """返回 (problems, advisories)。纯函数，便于单测穷举。

    problems 仍拒绝写入（B/C：账真与契约）；advisories 不拦——照写入，
    如实记进 metadata.advisories 随版本走（判决拆除批 3w，
    docs/verdict_demolition/verdicts_writing_nodes.md hypothesis 节）。
    """
    problems: list[str] = []
    advisories: list[str] = []

    if verdict not in VERDICTS:
        problems.append(f"verdict 必须是 {list(VERDICTS)} 之一，收到 {verdict!r}")

    # 「hypotheses 不能为空」已删（判决拆除 research_state.py:176 档一：
    # 非空闸，且与 2026-08-16「假设非必需」演进矛盾）。

    seen: set[str] = set()
    for row in hypotheses:
        hid = str(row.get("id") or "").strip()
        if not hid:
            problems.append("每条 hypothesis 必须有 id（如 H1）")
            continue
        if hid in seen:
            problems.append(f"{hid} 重复出现")
        seen.add(hid)
        problems.extend(f"{hid}: {issue}" for issue in observation_problems(row))
        status = str(row.get("status") or "").strip()
        if status not in STATUSES:
            problems.append(f"{hid}.status 必须是 {sorted(STATUSES)} 之一，收到 {status!r}")
            continue
        evidence = row.get("evidence")
        evidence_list = [str(x).strip() for x in evidence] if isinstance(evidence, list) else []
        evidence_list = [x for x in evidence_list if x]
        if status in EVIDENCE_REQUIRED_STATUSES and not evidence_list:
            problems.append(
                f"{hid} 判为 {status} 但没给 evidence —— "
                "填 experiment 产物 id 或 run id；无证据的裁决不算裁决"
            )
        if status == "withdrawn" and not str(row.get("withdrawn_reason") or "").strip():
            # 判决拆除 research_state.py:200 拆条：**冻结 prereg 约束的假说**
            # 撤回必须写 reason——升 B 保留（withdrawn_reason 就是 S4 申报机制，
            # 不申报账变假）；未冻结的工作假说降格 H-OB1（如实提醒，不拒绝）。
            if hid in frozen_ids:
                problems.append(
                    f"{hid} 是已冻结 pre_registration 的条目，撤回必须写 "
                    "withdrawn_reason（预注册偏离必须申报）"
                )
            else:
                advisories.append(f"{hid} 撤回未写 withdrawn_reason——建议补上撤回理由")

    if parent_meta is not None:
        if not change_reason.strip():
            # 判决拆除 research_state.py:204 降格→H-OB1。
            advisories.append(
                "有父版本但 change_reason 为空——版本链没有理由等于没有链，建议补写"
            )
        missing = sorted(set(_hypothesis_map(parent_meta)) - seen)
        if missing:
            problems.append(
                "上一版的假说不得凭空消失：" + ", ".join(missing) +
                "。要放弃请显式给 status=withdrawn + withdrawn_reason，"
                "或给出 refuted/inconclusive 裁决"
            )

    missing_frozen = sorted(frozen_ids - seen)
    if missing_frozen:
        problems.append(
            "已冻结 pre_registration 中的假说必须全部在册：" + ", ".join(missing_frozen) +
            "。冻结之后把假说从研究状态里抹掉，等价于绕过冻结"
        )

    if verdict == "ready_candidate":
        # 判决拆除 research_state.py:232 降格→H-OB1：带未裁决条目宣布
        # ready_candidate 不再拒绝——如实记进 advisories，写作面与 referee
        # 都看得见「哪些条目还 active」。
        unresolved = sorted(
            str(row.get("id") or "").strip()
            for row in hypotheses
            if str(row.get("status") or "") in ACTIVE_STATUSES
        )
        if unresolved:
            advisories.append(
                "verdict=ready_candidate 但仍有未裁决的条目：" +
                ", ".join(unresolved) +
                "（supported/refuted/inconclusive/withdrawn 均可为终态）——"
                "该状态差随本版本如实记录，交 reviewer/referee 裁量"
            )

    return problems, advisories


# ── 渲染 ──────────────────────────────────────────────────────────────


def render_markdown(
    *,
    version: int,
    parent_version: int | None,
    verdict: str,
    change_reason: str,
    research_question: str,
    hypotheses: list[dict[str, Any]],
    plan_version: str,
    completed_experiments: list[dict[str, Any]],
    gaps: list[str],
    next_steps: list[str],
    research_issues: list[dict] | None = None,
    research_directions: list[dict] | None = None,
) -> str:
    lines = [f"# {research_question.strip() or 'Research state'}", ""]
    if change_reason.strip():
        lines += [change_reason.strip(), ""]
    for row in hypotheses:
        proposition = row.get("proposition") or row.get("id")
        note = row.get("note") or row.get("withdrawn_reason")
        lines.append(f"- **{proposition}** ({row.get('status')})" + (f" — {note}" if note else ""))
        if row.get("evidence"):
            lines.append("  " + ", ".join(str(x) for x in row["evidence"]))
    if completed_experiments:
        lines += ["", "## Experiments", ""]
        for row in completed_experiments:
            ref = row.get("run_id") or row.get("artifact_id") or "?"
            lines.append(
                f"- `{ref}` — credibility: {row.get('credibility', 'unknown')}"
                + (f" — {row['note']}" if row.get("note") else "")
            )
    if gaps:
        lines += ["", "## Open questions", ""] + [f"- {item}" for item in gaps]
    if research_issues:
        lines += ["", "## Questions behind claims", ""]
        for issue in research_issues:
            link = f" · {issue['question_id']}" if issue.get("question_id") else ""
            lines.append(f"- [{issue['id']}{link} · {issue['role']}] {issue['question']}")
            lines.append(f"  {issue['claim']}")
            if reason := issue.get("why_it_matters"):
                lines.append(f"  {reason}")
    if research_directions:
        lines += ["", "## Research directions", ""]
        for direction in research_directions:
            lines.append(f"- [{direction['id']} · {direction['status']}] {direction['question']}")
            lines.extend(f"  {direction[k]}" for k in ("reason", "next_test") if direction.get(k))
    if next_steps:
        lines += ["", "## Next steps", ""] + [f"- {item}" for item in next_steps]
    references = [f"Research State v{version}", verdict]
    if parent_version:
        references.append(f"previous v{parent_version}")
    if plan_version:
        references.append(f"plan {plan_version}")
    lines += ["", " · ".join(references)]
    return "\n".join(lines) + "\n"


# ── 工具 ──────────────────────────────────────────────────────────────


async def _update_research_state(
    state: State,
    verdict: str = "",
    hypotheses: list[dict[str, Any]] | None = None,
    change_reason: str = "",
    research_question: str = "",
    plan_version: str = "",
    completed_experiments: list[dict[str, Any]] | None = None,
    gaps: list[str] | None = None,
    next_steps: list[str] | None = None,
    protocol_version: dict | None = None,
    issue_updates: list[dict] | None = None,
    direction_updates: list[dict] | None = None,
    **_: Any,
) -> dict[str, Any]:
    from core.study_history import assigned_protocol, pinned_protocol
    ongoing = research_issues.enabled(state)
    if not ongoing and (issue_updates is not None or direction_updates is not None):
        return {"status": "error", "error": "更新研究缺口与探索方向仅适用于持续科研。"}
    from core.research_state_reader import metadata_versions

    versions = metadata_versions(state)
    # One global revision sequence, with a separate scientific lineage per study.
    version = versions[-1][0] + 1 if versions else 1
    prior = research_issues.scoped_versions(state, versions) if ongoing else versions
    parent_version = prior[-1][0] if prior else None
    parent_meta = _meta(prior[-1][1]) if prior else None
    rows = (parent_meta or {}).get("hypotheses", []) if hypotheses is None else hypotheses
    selected = assigned_protocol(state)
    if protocol_version:
        requested = pinned_protocol(state, protocol_version)
        if not requested or (selected and requested != selected):
            return {"status": "error", "error": "指定的协议与已绑定任务、版本或原始字节不符"}
        selected = requested
    elif not selected and not state.task_instance_uuid and (parent_meta or {}).get("protocol_version"):
        selected = pinned_protocol(state, parent_meta["protocol_version"])
        if not selected:
            return {"status": "error", "error": "上版研究状态引用的协议版本不可核对；请检查原始记录"}
    frozen_ids = protocol_question_ids(selected[1]) if selected else set()
    selector = ({"artifact_id": selected[0], "version": selected[1]["version"],
                 "sha256": selected[1]["content_hash"]} if selected else None)

    problems, advisories = validate_update(
        parent_meta=parent_meta,
        hypotheses=rows,
        verdict=str(verdict or "").strip(),
        change_reason=str(change_reason or ""),
        frozen_ids=frozen_ids,
    )
    if problems:
        return {
            "status": "error",
            "error": "research_state 未通过校验",
            "problems": problems,
            "advisories": advisories,
            "parent_version": parent_version,
            "frozen_prereg_hypotheses": sorted(frozen_ids),
        }

    records = {}
    if ongoing:
        try:
            records = research_issues.updated_records(
                state, prior, selector, rows, issue_updates, direction_updates)
        except ValueError as exc:
            return {"status": "error", "error": str(exc), "parent_version": parent_version}

    if ongoing and parent_meta and selector == parent_meta.get("protocol_version"):
        if gaps is None:
            gaps = parent_meta.get("gaps")
        if not research_question:
            research_question = parent_meta.get("research_question") or ""
    experiments = [r for r in (completed_experiments or []) if isinstance(r, dict)]
    gap_list = [str(x) for x in (gaps or []) if str(x).strip()]
    step_list = [str(x) for x in (next_steps or []) if str(x).strip()]

    content = render_markdown(
        version=version,
        parent_version=parent_version,
        verdict=verdict,
        change_reason=change_reason,
        research_question=research_question,
        hypotheses=rows,
        plan_version=plan_version,
        completed_experiments=experiments,
        gaps=gap_list,
        next_steps=step_list,
        **records,
    )
    from core.study_history import working_study_scope
    metadata = {
        **records,
        "version": version,
        "parent_version": parent_version,
        "protocol_version": selector,
        "change_reason": change_reason,
        "research_question": research_question,
        "working_study_scope": working_study_scope(state),
        "verdict": verdict,
        "hypotheses": rows,
        "plan_version": plan_version,
        "completed_experiments": experiments,
        "gaps": gap_list,
        "next_steps": step_list,
        "frozen_prereg_hypotheses": sorted(frozen_ids),
        # 降格项的如实记录（判决拆除批 3w）：未过项随版本落盘，reviewer 可见。
        "advisories": advisories,
    }
    from core.kb_file_evidence import pin_artifacts, pin_project_files
    if parent_meta and rows == parent_meta.get("hypotheses"):
        # A plan-only update must not rebind a judgment to newer evidence.
        for field in ("artifact_evidence_pins", "file_evidence_pins", "question_pins"):
            if field in parent_meta:
                metadata[field] = parent_meta[field]
    else:
        artifacts = pin_artifacts(state, rows)
        # An empty map records that no native artifacts were available at save.
        metadata["artifact_evidence_pins"] = artifacts
        file_pins = pin_project_files(state, rows)
        if file_pins:
            metadata["file_evidence_pins"] = {
                ref: pin for ref, pin in file_pins.items() if ref not in artifacts}
        if parent_meta:
            # An unchanged question keeps its own pin even when a sibling
            # remeasures the same file. A single flat map cannot express both.
            from core.research_state_reader import question_pins
            from core.scientific_questions import substance
            carried = {}
            previous = _hypothesis_map(parent_meta)
            for row in rows:
                key = str(row["id"]).strip()
                # Adding translations cannot silently re-pin a changed file.
                if key not in previous or substance(row) != substance(previous[key]):
                    continue
                refs = {s.strip() for s in row.get("evidence") or [] if isinstance(s, str)}
                scoped = {}
                for field, values in question_pins(parent_meta, row).items():
                    scoped[field] = {s: pin for s, pin in values.items() if s in refs}
                if any(scoped.get(field, {}) != {
                    s: pin for s, pin in metadata.get(field, {}).items() if s in refs
                } for field in ("artifact_evidence_pins", "file_evidence_pins")):
                    carried[key] = scoped
            if carried:
                metadata["question_pins"] = carried
    from core.learning_review import pin_question_review
    pin_question_review(state, metadata, parent_meta)

    # Pin opinions actually cited by the hypotheses, including their version at this save.
    from shared.lib.scientific_assessments import pinned_assessment
    pins = []
    for identifier in dict.fromkeys(ref for row in rows for ref in (row.get("evidence") or [])
                                    if isinstance(ref, str) and ref.startswith("analysis_report__")):
        opinion = state.read_artifact(identifier)
        if opinion:
            pin = {"artifact_id": identifier, "version": opinion.get("version"), "content_hash": opinion.get("content_hash")}
            if pinned_assessment(state, pin):
                pins.append(pin)
    if pins:
        metadata["scientific_assessment_refs"] = pins
    # 走 typed 写入口：research_state 是裁决凭据，通用 save_artifact 造不出来。
    from core.artifact_capabilities import save_typed_artifact

    saved = save_typed_artifact(
        state,
        artifact_type=ARTIFACT_TYPE,
        name=CANONICAL_NAME,
        content=content,
        metadata=metadata,
    )

    resolved = sum(1 for r in rows if str(r.get("status")) in RESOLVED_STATUSES)
    result = {
        "status": "success",
        "artifact_id": saved.get("artifact_id") or CANONICAL_ID,
        "version": version,
        "parent_version": parent_version,
        "verdict": verdict,
        "n_hypotheses": len(rows),
        "n_resolved": resolved,
    }
    if records:
        result["issue_ids"] = [r["id"] for r in records["research_issues"]]
        result["direction_ids"] = [r["id"] for r in records["research_directions"]]
    if advisories:
        result["advisories"] = advisories
    return result


async def _read_research_state(state: State, version: int | None = None, **_: Any) -> dict[str, Any]:
    from core import research_state_reader

    return research_state_reader.read_for_state(state, version)


_HYPOTHESIS_ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        **QUESTION_SCHEMA,
        "falsification_criteria": {"type": "string", "description": "已明确的检验或反证条件"},
        "proposition": {"type": "string", "description": "需要检验的陈述；描述性问题可以留空"},
        "id": {
            "type": "string",
            "description": (
                "与 pre_registration 一致的条目 id。命题裁决型 → 假说 id（如 H1）；"
                "非裁决型研究没有假说 → 用 Inquiry Contract 里的问题 id（如 Q1）"
            ),
        },
        "status": {
            "type": "string",
            "enum": sorted(STATUSES),
            "description": "active=未裁决；supported/refuted 需 evidence；inconclusive=做了但无结论；withdrawn 需 withdrawn_reason",
        },
        "evidence": {
            "type": "array",
            "items": {"type": "string"},
            "description": "裁决引用的产物 id、run id 或项目文件路径。普通文件按本次保存时的内容核对。",
        },
        "note": {"type": "string"},
        "scope_dimensions": {"type": "object", "description": "适用条件及单位，未知条件请明确标注。"},
        "withdrawn_reason": {"type": "string"},
    },
    "required": ["id", "status"],
}


register_tool(
    ToolDefinition(
        name="update_research_state",
        description=(
            "For measured comparisons, record scope_dimensions, atomic observations "
            "with source and n_used, limitations including exceptions, and the next_test. "
            "Keep estimates separate from forecasts. Never invent missing values.\n"
            "写入新一版 research_state（研究状态）。**版本号由工具计算，不要自己报。**\n"
            "机械门禁（拒绝写入）：上一版的假说不得凭空消失（要放弃就显式 "
            "withdrawn；冻结条目还必须写 withdrawn_reason）；假说判为 "
            "supported/refuted 必须给 evidence；本次选定协议的条目保留在册。\n"
            "建议项（不拦写入，如实记进 metadata.advisories）：有父版本时写 "
            "change_reason；ready_candidate 前尽量裁决完所有条目。\n\n"
            "**Use when**：首轮 —— 按实际问题建 v1，可不含假设；后续轮 —— 读完 experiment "
            "结果、更新完假说状态之后出新版本。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                **research_issues.UPDATE_SCHEMA,
                "verdict": {
                    "type": "string",
                    "enum": list(VERDICTS),
                    "description": (
                        "continue=按计划继续；pivot=改方向（须在 change_reason 说明）；"
                        "ready_candidate=建议复核成文条件；abort=结束当前路线。"
                        "持续科研会继续探索，成文仍须复核。"
                    ),
                },
                "hypotheses": {
                    "type": "array",
                    "items": _HYPOTHESIS_ITEM_SCHEMA,
                    "description": (
                        "在册条目。有假说就填假说；非命题裁决型研究填 Inquiry "
                        "Contract 的问题（Q1/Q2…），status 表示这个问题答完没有"
                    ),
                },
                "change_reason": {"type": "string", "description": "相对上一版改了什么、为什么"},
                "research_question": {"type": "string"},
                "protocol_version": {"type": "object", "description": "可选，本次采用的固定方案。给 artifact_id、version、sha256。"},
                "plan_version": {"type": "string", "description": "当前 research_plan 的版本标识"},
                "completed_experiments": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "run_id": {"type": "string"},
                            "artifact_id": {"type": "string"},
                            "credibility": {"type": "string"},
                            "note": {"type": "string"},
                        },
                    },
                },
                "gaps": {"type": "array", "items": {"type": "string"}},
                "next_steps": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["verdict"],
        },
        allowed_node_types=["analysis"],
    ),
    _update_research_state,
)

register_tool(
    ToolDefinition(
        name="read_research_state",
        description=(
            "读当前（或指定版本的）research_state。**后续轮 Analysis 的第一件事** —— "
            "先知道上一轮判到哪、哪些假说还没裁决，再决定这一轮做什么。"
            "首轮返回 exists=false。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "version": {"type": "integer", "description": "省略 = 最新版"},
            },
        },
        allowed_node_types=["analysis"],
    ),
    _read_research_state,
)
