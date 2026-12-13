"""Manuscript argument and evidence placement; never changes research records."""

from __future__ import annotations

import json


def argument_guidance(document_kind: str) -> str:
    common = (
        "显式多问与必达项以用户请求为准；聚焦不能授权删去用户要求。必要且相互依赖的子问可以共同支撑论证，"
        "不规定问题数量，也不规定每题独立一节。不擅改上游研究记录、注册终态或原始证据。"
        "拆分、合并或重编上游研究问题编号（如 Q1–Q5）时，在 outline.question_crosswalk 声明来源映射与计数口径，"
        "不将既有编号静默复用于不同上游问题，并确保各章节表格分题计数一致。"
        "发现摘要或已有结论与原件冲突时，以可核查证据为依据，如实修订稿件解释并请求Analysis复核；"
        "不为服从旧状态标签而保留错误主张。需要新研究时遵守用户范围并明确委派。"
    )
    if document_kind == "project_summary":
        return (
            "项目总结：按用户要求逐项回顾项目工作、成果、证据和适用边界；不能套用单篇研究论文的选材标准，"
            "把独立成果静默移出总结。可以概括共同认识，同时保留各项工作的可追溯位置。" + common
        )
    return (
        "研究论文：明确本文要回答的问题和最有证据的发现，说明哪些方法、结果及相依子问对这条论证必要。"
        "可以围绕一个主问题，也可以保留用户明确要求或论证所需的多个问题。独立成果可以安排在附录、项目报告或后续研究，"
        "但必须记录去向与理由，原材料仍留在项目。证明、反例、数据表和图都是证据形式，按读者需要选择。"
        + common
    )


def argument_context(brief: dict, outline: dict | None) -> str:
    plan = outline or {}
    kind = str(
        brief.get("document_kind")
        or ("project_summary" if brief.get("genre") == "project_summary" else "research_article")
    )
    rows = ["# 本稿的论证与选材", argument_guidance(kind)]
    if brief.get("source_request"):
        rows.append("## 原写作请求（不得用选材声明覆盖）\n" + str(brief["source_request"]))
    if brief.get("required_questions"):
        rows.append(
            "## 用户明确要求的问题\n" + json.dumps(brief["required_questions"], ensure_ascii=False)
        )
    focus = plan.get("editorial_focus")
    if focus:
        rows.append(
            "## 全稿主张与材料去向（project_only/future 的材料不据此编入正文）\n"
            + json.dumps(focus, ensure_ascii=False)
        )
    else:
        rows.append(
            "旧提纲未单列选材声明：继续依照用户请求与现有主张写作，不凭模板新增问题或扩展研究范围。"
        )
    if plan.get("question_coverage"):
        rows.append(
            "## 明确问题的稿件位置\n" + json.dumps(plan["question_coverage"], ensure_ascii=False)
        )
    if plan.get("question_crosswalk"):
        rows.append(
            "## 问题编号映射（question_crosswalk：拆分/合并/重编与计数口径）\n"
            + json.dumps(plan["question_crosswalk"], ensure_ascii=False)
        )
    return "\n\n".join(rows)


def focus_problems(brief: dict, outline: dict, known_ids: set[str]) -> list[str]:
    """Report malformed source links/declared coverage, not scientific sufficiency."""
    problems = []
    parts = [part for part in outline.get("parts") or [] if isinstance(part, dict)]
    part_ids = {str(part.get("id")) for part in parts}
    placements = {}
    focus = outline.get("editorial_focus")
    if focus is not None and not isinstance(focus, dict):
        problems.append("editorial_focus 必须是对象；旧提纲可不填，不能以格式字段重建研究任务")
    elif isinstance(focus, dict):
        selections = focus.get("evidence_selection") or []
        if not isinstance(selections, list):
            problems.append("editorial_focus.evidence_selection 必须是列表")
            selections = []
        for selection in selections:
            if not isinstance(selection, dict):
                problems.append("editorial_focus.evidence_selection 的每项必须是对象")
                continue
            if selection.get("placement") not in {"body", "appendix", "project_only", "future"}:
                problems.append(
                    "材料 placement 只能是 body/appendix/project_only/future；"
                    "只记录选材，不移动原件"
                )
            evidence = selection.get("evidence") or []
            if not isinstance(evidence, list):
                problems.append("选材 evidence 必须是卷宗 id 列表")
                continue
            for identity in evidence:
                if not isinstance(identity, str):
                    problems.append("选材 evidence 的每项必须是卷宗 id 字符串")
                    continue
                if identity not in known_ids and identity != "user_prompt":
                    problems.append(f"选材 evidence id {identity!r} 不在卷宗里")
                placements[identity] = selection.get("placement")
        for part in parts:
            for subsection in part.get("subsections") or [part]:
                for claim in subsection.get("claims") or []:
                    for identity in claim.get("evidence") or []:
                        placement = placements.get(identity)
                        if placement in {"project_only", "future"} or (
                            placement == "appendix" and part.get("id") != "appendix"
                        ):
                            problems.append(
                                f"{part.get('id')}: evidence {identity} 的选材去向是 {placement}，"
                                "与实际主张位置冲突；修正声明或提纲，不移动原证据"
                            )
    coverage = outline.get("question_coverage") or {}
    for question in brief.get("required_questions") or []:
        identity = question["id"]
        entry = coverage.get(identity) if isinstance(coverage, dict) else None
        placement = entry.get("placement") if isinstance(entry, dict) else None
        if placement not in {"body", "appendix"}:
            problems.append(
                f"用户明确要求的 {identity} 未安排在 body/appendix；"
                "聚焦不能静默省略，须保留回答或先取得范围变更"
            )
        elif entry.get("part") not in part_ids or (
            placement == "appendix" and entry.get("part") != "appendix"
        ):
            problems.append(
                f"用户明确要求的 {identity} 须指向实际提纲部件 part；"
                "附录回答须有 appendix 部件，不能只留位置承诺"
            )
    crosswalk = outline.get("question_crosswalk")
    if crosswalk is not None:
        if not isinstance(crosswalk, list):
            problems.append("question_crosswalk 必须是对象列表")
        else:
            valid_mappings = {"identity", "renumber", "split", "merge", "dropped"}
            all_sources: set[str] = set()
            seen_paper_ids: dict[str, str] = {}
            parsed_entries: list[dict] = []
            for idx, entry in enumerate(crosswalk, start=1):
                if not isinstance(entry, dict):
                    problems.append(f"question_crosswalk[{idx}] 必须是对象")
                    continue
                mapping = entry.get("mapping")
                if mapping not in valid_mappings:
                    problems.append(
                        f"question_crosswalk[{idx}].mapping 必须是 identity/renumber/split/merge/dropped"
                    )
                    continue
                src_ids = entry.get("source_ids")
                if not isinstance(src_ids, list) or not src_ids or any(
                    not isinstance(s, str) or not s.strip() for s in src_ids
                ):
                    problems.append(f"question_crosswalk[{idx}].source_ids 必须是非空字符串列表")
                    continue
                clean_sources = [s.strip() for s in src_ids]
                all_sources.update(clean_sources)
                paper_id = str(entry.get("paper_id") or "").strip()
                if mapping != "dropped" and not paper_id:
                    problems.append(f"question_crosswalk[{idx}] 非 dropped 项必须提供 paper_id")
                    continue
                part_ref = entry.get("part")
                if mapping != "dropped" and part_ref is not None and part_ref not in part_ids:
                    problems.append(
                        f"question_crosswalk[{idx}] ({paper_id}) 的 part={part_ref!r} 不在提纲部件中"
                    )
                if mapping == "identity" and clean_sources != [paper_id]:
                    problems.append(
                        f"question_crosswalk[{idx}] mapping='identity' 时 source_ids 必须与 paper_id ({paper_id}) 一致"
                    )
                if paper_id and mapping != "dropped":
                    if paper_id in seen_paper_ids and mapping != "merge":
                        problems.append(
                            f"question_crosswalk 中 paper_id={paper_id!r} 重复声明；合并请使用单条 mapping='merge'"
                        )
                    seen_paper_ids[paper_id] = mapping
                parsed_entries.append({
                    "index": idx,
                    "paper_id": paper_id,
                    "source_ids": clean_sources,
                    "mapping": mapping,
                    "reason": str(entry.get("reason") or "").strip(),
                    "counting_basis": str(entry.get("counting_basis") or "").strip(),
                })
            for item in parsed_entries:
                pid = item["paper_id"]
                if not pid or item["mapping"] == "dropped":
                    continue
                if pid in all_sources and pid not in item["source_ids"]:
                    if item["mapping"] not in {"renumber", "split", "merge"} or not (
                        item["reason"] or item["counting_basis"]
                    ):
                        problems.append(
                            f"question_crosswalk[{item['index']}] 的 paper_id={pid!r} 复用了其他上游问题编号"
                            f"（实际来源 {item['source_ids']}），须显式声明 mapping='renumber|split|merge' 并写明 reason 或 counting_basis"
                        )
    return problems
