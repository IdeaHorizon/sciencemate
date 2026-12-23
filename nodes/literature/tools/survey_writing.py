"""Writing uses for surveyed papers, independent of scientific evidence checks."""

from collections import defaultdict
import re

from shared.contrib.literature_identity import normalize_doi

ROLES = {
    "core": "核心研究（研究现状与讨论）",
    "background": "背景与理论（引言）",
    "method": "研究方法（方法与验证）",
    "related": "相关研究（引言与讨论）",
}

# The survey shows examples. The index retains the complete list for each use.
_PREVIEW_CHARS_PER_ROLE = 1600


def survey_guidance(state, topic):
    """Offer a single planning reminder without launching any search or download."""
    if state is None:
        return
    flags = state.hook_state
    if (flags.get("_request_mode", "landscape") != "landscape" or flags.get("literature_topic_limits")
            or flags.get("literature_writing_guidance") or not (topic or flags.get("_request_mode"))):
        return
    flags["literature_writing_guidance"] = True
    return (
        "综述或论文调研先筛已有候选和相邻线索，单专题全面初筛用 screening_scope=all。"
        "若引言、方法或讨论缺依据，在授权和预算内沿用原专题，单独检索基础理论、方法来源或相关对照，"
        "无需附加本次实验的全部条件。核对原文再引用。定向查证或仅初筛时不扩展。"
    )


def update_guide(pool, manifest):
    """Rebuild pointers after review, correction or re-screening. Never copy a claim."""
    manifest.pop("writing_guide", None)
    if pool.state.hook_state.get("_request_mode", "landscape") != "landscape":
        return
    papers = manifest["papers"]
    archived = defaultdict(list)
    for j, paper in enumerate(papers):
        if doi := normalize_doi(paper.get("doi")):
            archived[doi].append(j)
    by_role = {role: {} for role in ROLES}
    for i, row in enumerate(manifest.get("screening", ())):
        role = row.get("writing_role")
        if not row.get("batch_id") or row.get("decision") != "include" or role not in ROLES:
            continue
        topic, key = pool.rows[row["search_id"], row["candidate_index"]]
        _, _, paper = pool.screening_sources[topic, key]
        entry = {"screening_index": i, "title": row["candidate"],
                 "has_abstract": bool((paper.get("abstract") or "").strip())}
        if doi := normalize_doi(paper.get("doi")):
            entry["doi"] = doi
            if len(archived[doi]) == 1:
                entry["paper_index"] = archived[doi][0]
        elif re.fullmatch(r"(?:\d{4}\.\d{4,5}|[a-z.-]+/\d{7})(?:v\d+)?", str(paper.get("arxiv_id") or ""), re.I):
            entry["arxiv_id"] = paper["arxiv_id"]
        if paper.get("year"):
            entry["year"] = paper["year"]
        # A work may help with two different parts of the manuscript. Keep
        # every topic judgement in screening, count it only once per use.
        previous = by_role[role].get(key)
        if previous is None or (entry["has_abstract"] and not previous["has_abstract"]):
            by_role[role][key] = entry

    def priority(entry):
        row = manifest["screening"][entry["screening_index"]]
        paper = papers[entry["paper_index"]] if "paper_index" in entry else {}
        return (paper.get("reading_state") != "claim_evidence_located",
                paper.get("fulltext_status") != "downloaded", not row.get("inspect"),
                not entry["has_abstract"], row["candidate_index"], row["search_id"])

    guide = {role: sorted(items.values(), key=priority) for role, items in by_role.items() if items}
    if guide:
        manifest["writing_guide"] = guide


def _source(entry, papers):
    if "paper_index" in entry:
        i = entry["paper_index"]
        paper = papers[i]
        pages = sorted({c["page"] for c in paper.get("claim_checks", ())
                        if c["status"] == "quote_located"})
        if pages:
            return f"原文摘录见 papers[{i}] 第 " + "、".join(map(str, pages)) + " 页"
        if paper.get("fulltext_status") == "downloaded":
            return f"已获取全文，待核对 papers[{i}]"
    return "题名和摘要" if entry["has_abstract"] else "仅题名"


def render_guide(manifest):
    guide = manifest.get("writing_guide")
    if not guide:
        return []
    lines = ["## 写作参考", "",
             "以下用途来自题名和摘要初筛。引用具体结论前，请先核对原文和适用条件。",
             "各类列出代表文献。全部线索见阅读索引 writing_guide，按 screening_index 可查逐篇理由。", ""]
    for role, entries in guide.items():
        lines.extend([f"### {ROLES[role]} · {len(entries)} 篇", ""])
        used = 0
        for entry in entries:
            i = entry["screening_index"]
            row = manifest["screening"][i]
            source = _source(entry, manifest["papers"])
            identifier = f" · {entry['doi']}" if entry.get("doi") else ""
            if entry.get("arxiv_id"):
                identifier = f" · arXiv:{entry['arxiv_id']}"
            year = f"（{entry['year']}）" if entry.get("year") else ""
            line = f"- {row['candidate']}{year}{identifier}（{source}，screening[{i}]）  {row['reason']}"
            if used and used + len(line) > _PREVIEW_CHARS_PER_ROLE:
                lines.append(f"- 其余文献见阅读索引 writing_guide.{role}。")
                break
            lines.append(line)
            used += len(line)
        lines.append("")
    return lines
