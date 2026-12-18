"""Keep significant comparisons traceable without crawling a bibliography."""
from __future__ import annotations

import hashlib
import re

from shared.contrib.literature_identity import normalize_doi, normalize_title, paper_identity


_LEADS = "_literature_comparison_leads"
_TABLE = re.compile(r"\b(?:tab(?:le)?\.?\s+[A-Z]?\d+|baselines?|comparators?)\b|表\s*\d+|对照方法", re.I)
_CITATION = re.compile(
    r"(?<![\w-])(?P<label>[A-Z][\w+.-]{1,50})\s+"
    r"\((?P<author>[A-Z][\w'’\-]+)\s+et\s+al\.,?\s+(?P<year>(?:19|20)\d\d)[a-z]?\)")


def table_leads(state, source, page, text, digest):
    """Literal author-year mentions near a table. Select only those used later."""
    identity = paper_identity(source)
    if not identity or not _TABLE.search(text):
        return []
    hints = []
    cache = state.hook_state.setdefault(_LEADS, {}).setdefault(identity, {})
    text = re.sub(r"(?<=[A-Za-z])-\r?\n(?=[a-z])", "", text)
    for match in _CITATION.finditer(text):
        nearby = list(_TABLE.finditer(text, max(0, match.start() - 700), match.start()))
        if not nearby:
            continue
        fields = match.groupdict()
        label = fields["label"]
        if label.lower() in {"and", "from", "by", "to", "see", "in", "the", "with", "as"}:
            continue
        location = next((m[0] for m in reversed(nearby) if any(c.isdigit() for c in m[0])), nearby[-1][0])
        hint = {**fields, "source": identity, "source_page": page, "location": location,
                "quote": match[0], "page_text_sha256": digest,
                "query": " ".join([label, fields["author"], fields["year"]])}
        if any(h["query"] == hint["query"] for h in hints):
            continue
        cache.setdefault(hint["query"], hint)
        hints.append({"label": label, "page": page, "query": hint["query"]})
    return hints


def _mentions(label, text):
    return re.search(r"(?<![a-z0-9_-])" + re.escape(label) + r"(?![a-z0-9_-])", text, re.I)


def mentioned_leads(state, manifest):
    used = manifest.get("synthesis", "") + "\n" + "\n".join(
        row["candidate"] for row in manifest.get("screening", [])
        if row["decision"] != "exclude" and not row.get("batch_id"))
    cache = state.hook_state.get(_LEADS, {})
    for source in manifest["papers"]:
        for lead in cache.get(paper_identity(source), {}).values():
            # A single caption may name dozens of baselines. The question
            # or review must actually use this label to make it a key lead.
            check = next((c for c in source.get("claim_checks", []) if c.get("page") == lead["source_page"]
                          and _mentions(lead["label"], c["question"])), None)
            if check or _mentions(lead["label"], used):
                yield {**lead, "question": check["question"] if check else f"{lead['label']} 是否支持综述中的对照结论？",
                       "decision": "unknown", "reason": "仅在他文对照中出现，需独立查证原文"}


def citation_key(row):
    return row["source"], row["source_page"], normalize_title(row["label"]), row["question"]


def _explicit_lead(papers, item):
    keys = ("label", "quote", "location", "question", "reason", "decision")
    if not isinstance(item, dict) or any(not isinstance(item.get(k), str) or not item[k].strip() for k in keys):
        raise ValueError("key_citations requires a labelled source, question and decision with a reason")
    i = item["paper_index"]
    if type(i) is not int or not 0 <= i < len(papers) or type(item.get("page")) is not int or item["page"] < 1:
        raise ValueError("invalid source paper or page for key citation")
    if item["decision"] not in {"include", "exclude", "unknown"}:
        raise ValueError("invalid citation decision")
    result = {k: item[k].strip() for k in keys}
    if match := _CITATION.fullmatch(result["label"]):
        result.update(match.groupdict())
    for key in ("year", "author", "title", "doi", "page_text_sha256"):
        if item.get(key):
            result[key] = str(item[key]).strip()
    result.update(source=paper_identity(papers[i]), source_page=item["page"],
                  query=result.get("title") or " ".join(result.get(k, "") for k in ("label", "author", "year")).strip(),
                  requested_decision=result["decision"], rationale=result["reason"])
    return result


def _numbered_reference(source, quote):
    """Recover one numbered bibliographic lead without treating it as independent evidence."""
    citing = re.findall(r"\b([\w'’\-]+)\s+et\s+al\.?\s*\[(\d{1,4})\]", quote, re.I)
    if len(citing) != 1:
        return
    author, number = citing[0]
    marker = re.compile(r"^\s*\[" + number + r"\]\s+", re.M)
    from .reading import _pdf_path
    result = None
    try:
        import fitz
        with fitz.open(_pdf_path(source)) as doc:
            for i in range(len(doc) - 1, -1, -1):
                text = doc[i].get_text()
                for match in marker.finditer(text):
                    body = re.split(r"\n\s*(?:\[\d+\]\s+|\d+\s*$)", text[match.start():], maxsplit=1)[0]
                    entry = " ".join(body.split())
                    if not _mentions(author, entry[:120]) or not re.search(r"\b(?:19|20)\d\d\b", entry):
                        continue
                    if result or len(entry) > 700:
                        return
                    result = {"page": i + 1, "number": int(number), "text": entry,
                              "page_text_sha256": hashlib.sha256(text.encode()).hexdigest()}
    except (ImportError, OSError, ValueError, RuntimeError):
        return
    return result


def _author_line(names):
    # Index rows contain a list of names, while a source citation often
    # supplies the same names as one line. Keep order and name boundaries.
    if isinstance(names, (list, tuple)):
        names = ", ".join(str(name).strip() for name in names if name)
    return re.sub(r"\s*[,;、]\s*", ", ", normalize_title(names))


def _resolve(lead, papers, verify):
    # Re-derive both ends on every save. Neither a previous decision nor a
    # citation in another author's comparison can verify the current question.
    for key in ("target", "target_page", "target_location", "reference_entry"):
        lead.pop(key, None)
    lead["decision"] = "unknown"
    origins = [p for p in papers if paper_identity(p) == lead["source"]]
    title, doi = normalize_title(lead.get("title")), normalize_doi(lead.get("doi"))
    if len(origins) == 1:
        origin_doi = normalize_doi(origins[0].get("doi"))
        if ((doi and doi == origin_doi) or
                (not doi and title and title == normalize_title(origins[0].get("title"))
                 and not any(p is not origins[0] and normalize_title(p.get("title")) == title for p in papers))):
            lead["reason"] = "来源与被引文献填了同一篇。该文自身的实验请放入 checks，独立对照请提供另一篇的题名或 DOI。"
            return
    if len(origins) != 1 or normalize_title(lead["label"]) not in normalize_title(lead["quote"]):
        lead["reason"] = "引文与来源无法唯一对应"
        return
    origin = verify(origins[0], dict(lead, page=lead["source_page"], scope="passage"))
    if origin.get("page_text_sha256"):
        lead["page_text_sha256"] = origin["page_text_sha256"]
    if origin["status"] != "quote_located":
        lead["reason"] = origin["reason"]
        return
    author = _author_line(lead.get("author"))
    candidates = []
    for paper in papers:
        if paper is origins[0] or paper_identity(paper) == lead["source"]:
            continue
        if doi and normalize_doi(paper.get("doi")) != doi:
            continue
        name = normalize_title(paper.get("title"))
        if title and title != name:
            continue
        if not title and not doi and (not author or normalize_title(lead["label"]) not in name):
            continue
        if lead.get("year") and paper.get("year") and str(lead["year"]) != str(paper["year"]):
            continue
        if author and not re.search(r"(?<!\w)" + re.escape(author) + r"(?!\w)",
                                    _author_line(paper.get("authors"))):
            continue
        candidates.append(paper)
    if len(candidates) != 1:
        if entry := _numbered_reference(origins[0], lead["quote"]):
            lead["reference_entry"] = entry
        lead["reason"] = "未找到唯一匹配的独立文献，需按题名、作者或 DOI 补查"
        return
    target = candidates[0]
    lead["target"] = paper_identity(target)
    if lead.get("requested_decision") == "exclude":
        lead.update(decision="exclude", reason=lead["rationale"])
        return
    if target.get("fulltext_status") != "downloaded":
        lead["reason"] = "尚未取得被引论文的独立全文"
        return
    check = next((c for c in target.get("claim_checks", []) if c["question"] == lead["question"]), None)
    if not check or check["status"] != "quote_located":
        lead["reason"] = check["reason"] if check else "缺少被引论文对同一问题的原文核对，请核对两处 question 是否一致"
        return
    lead.update(target_page=check["page"], target_location=check["location"])
    if lead.get("requested_decision") == "include":
        lead.update(decision="include", reason=lead["rationale"])
    else:
        lead["reason"] = lead.get("rationale") or "已定位原文，尚未给出纳入或排除理由"


def update_citations(state, manifest, explicit, verify):
    # Reconsider automatic leads when a later review excludes the method.
    # Other topics still referring to it can add it back below.
    excluded = [r["candidate"] for r in manifest.get("screening", [])
                if r["decision"] == "exclude" and not r.get("batch_id")]
    leads = {citation_key(row): row for row in manifest.get("key_citations", [])
             if "requested_decision" in row or not any(_mentions(row["label"], text) for text in excluded)}
    for item in explicit or []:
        row = _explicit_lead(manifest["papers"], item)
        leads[citation_key(row)] = row
    # One baseline can answer a method question and leave a causal comparison
    # open. Replace generic hints only, not other explicit questions.
    resolved = {k[:3] for k, row in leads.items() if "requested_decision" in row}
    leads = {k: row for k, row in leads.items() if "requested_decision" in row or k[:3] not in resolved}
    for row in mentioned_leads(state, manifest):
        key = citation_key(row)
        if key[:3] not in resolved:
            leads.setdefault(key, row)
    for row in leads.values():
        _resolve(row, manifest["papers"], verify)
        if row.get("requested_decision") == "unknown" and row["rationale"] != row["reason"]:
            row["reason"] = row["rationale"] + " " + row["reason"]
    if leads:
        manifest["key_citations"] = list(leads.values())
    else:
        manifest.pop("key_citations", None)
    return [row for row in leads.values() if row["decision"] == "unknown"]


_ABSENCE = re.compile(
    r"\b(?:no (?:other |prior |previous )?(?:one|work|papers?|stud(?:y|ies)|researchers?) "
    r"(?:has|have|ever|test\w*|compar\w*|report\w*|measur\w*|examin\w*)|"
    r"(?:has|have) never been (?:studied|tested|investigated))\b|"
    r"(?:(?:没有人|从未有人|无人|尚无人)(?:做|开展|研究|尝试|考察|发表|提出|探索|检验|验证|对比|比较|测试)|"
    r"(?:无一|没有一)(?:篇|项)(?:文献|研究|工作|论文|同时|直接|明确|报告|给出|测|验证|比较|对比)|"
    r"没有(?:任何)?(?:一篇|一项)?(?:研究|工作|论文)|没人(?:做|测|研究|试过)|"
    r"从未(?:在|有|被)(?:同一|任何|实验|研究|测|验证))", re.I)

_ONLY_RESULT = re.compile(
    r"(?<![非不])唯一(?:一篇|一项|的)?(?=同时|显式|明确|直接|在|针对|提出|使用|比较|验证|给出|报告|评估|涵盖|测量|"
    r"讨论|实现|研究|工作|论文|文献|考察|提供|量化|支持|证明|能[够在]|"
    r"(?:[“「『\"][^”」』\"。！？\n]{1,120}[”」』\"]的?)?(?:机制性|实验|实证|理论)?证据)")
_ONLY_STUDY = re.compile(r"\bthe only (?:known |published )?(?=paper\b|study\b|work\b|article\b)", re.I)


def qualified_text(text, gaps):
    """An unresolved comparator cannot justify a universal absence claim."""
    if not gaps:
        return text
    # Keep the actual method and findings. "Only" can also describe an
    # identifier, a control variable or one arm of an experiment.
    text = _ONLY_RESULT.sub("", text)
    text = _ONLY_STUDY.sub(lambda m: "an " if text[m.end():].lower().startswith("article") else "a ", text)
    if not _ABSENCE.search(text):
        return text
    parts = re.split(r"(?<=[。！？\n])|(?<=[.!?])(?=\s|$)", text)
    def qualify(part):
        if not _ABSENCE.search(part):
            return part
        if not re.search(r"[\u3400-\u9fff]", part):
            return " Prior work remains unverified for this comparison."
        return "相关对照仍待核实，现有材料不足以判断是否已有此项研究。"
    return "".join(map(qualify, parts)).strip()


def screening_note(row):
    """A rejection explains relevance. It cannot establish a negative finding.

    Keep this projection independent of overall search completeness. Even a
    fully screened set can contain papers for which only a title was read.
    Never rewrite the title, quoted cue, identifier or review decision.
    """
    if not isinstance(row, dict) or not isinstance(row.get("reason"), str):
        return row
    text = row["reason"]
    text = re.sub(r"(^|[，；。])(?:该研究|该文|全文)?(?:不含|不包含|不涉及|无)任何(?!证据|资料|线索)",
                  r"\1现有材料未能确认是否涉及", text)
    text = re.sub(r"(^|[，；。])无(?!监督|偏|需|法)(?=[^，；。]{1,36}(?:实验|成分|操作|对照)(?:[，；。]|$))",
                  r"\1现有材料未能确认是否有", text)
    text = re.sub(r"(^|[，；。])未(做|设置|进行|报告|给出|提供|使用)", r"\1现有材料未能确认是否\2", text)
    text = re.sub(r"\b(?:the|this) (?:paper|study) does not (include|report|test|use) any\b",
                  r"It remains unclear whether the study \1s any", text, flags=re.I)
    return dict(row, reason=text) if text != row["reason"] else row


def qualify_notes(value, gaps, *, prose=True):
    """Limit author commentary, never change a source title, quote, query or identifier."""
    if not gaps:
        return value
    if isinstance(value, str):
        return qualified_text(value, gaps) if prose else value
    if isinstance(value, list):
        return [qualify_notes(v, gaps, prose=prose) for v in value]
    if isinstance(value, dict):
        return {k: qualify_notes(v, gaps, prose=k in _COMMENTARY) for k, v in value.items()}
    return value


_COMMENTARY = {"reason", "rationale", "remaining", "detail", "details", "unknown", "impact", "limit",
               "implication", "limitation", "finding", "findings", "conclusion", "claim", "claims", "summary"}
