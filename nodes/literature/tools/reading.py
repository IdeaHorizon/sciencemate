"""Read a cited PDF page and carry the same evidence into the index and survey."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from pathlib import Path

from core.ledger import sha256_text
from core.tool_registry import ToolDefinition, register_tool
from .candidate_review import CandidatePool, render_coverage, render_screening_errors
from .citation_review import qualified_text, qualify_notes, screening_note, table_leads, update_citations
from .public_copy import evidence_url


def reading_state(paper):
    if any(c.get("status") == "quote_located" for c in paper.get("claim_checks", [])):
        return "claim_evidence_located"
    if paper.get("fulltext_status") == "downloaded":
        return "full_text_obtained"
    if paper.get("abstract"):
        origin = (paper.get("metadata_provenance") or {}).get("abstract") or paper.get("abstract_source")
        # Search-engine snippets and legacy abstracts of unknown origin stay partial.
        if (str(origin).lower() in {"pubmed", "crossref", "openalex", "semantic_scholar", "arxiv"}
                and paper.get("abstract_provenance") in {"source_cache", "source_index"}
                and not paper["abstract"].rstrip().endswith(("...", "…"))):
            return "source_abstract"
        return "snippet"
    return "snippet" if paper.get("snippet") else "metadata_only"


def _outcome(record):
    value = record.get("outcome")
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,79}", value) else "unknown"


def public_attempts(paper):
    """Keep each connection in order, without exposing proxy URLs or raw errors."""
    attempts = []
    for row in paper.get("public_copy_attempts") or ():
        if not isinstance(row, dict):
            continue
        attempt = {"url": evidence_url(row.get("url", "")), "outcome": _outcome(row)}
        for route in row.get("routes") or ():
            if not isinstance(route, dict):
                continue
            item = {"outcome": _outcome(route)}
            if route.get("route") in ("direct", "proxy"):
                item["route"] = route["route"]
            try:
                address = ipaddress.ip_address(str(route.get("address", "")))
            except ValueError:
                pass
            else:
                if address.is_global and not address.is_multicast and "%" not in str(address):
                    item["address"] = str(address)
            attempt.setdefault("routes", []).append(item)
        attempts.append(attempt)
    return attempts


def standard_attempts(paper):
    """Keep failed ordinary sources even when no alternate URL was found."""
    if paper.get("fulltext_reason") in {"invalid_arxiv_id", "conflicting_arxiv_id", "missing_arxiv_id"}:
        return [{"source": "arxiv", "outcome": paper["fulltext_reason"]}]
    if paper.get("fulltext_status") == "downloaded":
        return []
    failures = paper.get("fetch_failure_reasons") or {}
    sources = {"arxiv", "unpaywall", "publisher_direct", "edge_cdp", "browser", "pdf_url", "scihub"}
    reasons = {"unpaywall_reports_not_oa", "unpaywall_unavailable_or_unconfigured",
               "oa_status_unavailable", "empty_pdf", "title_mismatch", "document_too_large",
               "doi_not_confirmed_on_first_page", "insufficient_body_text", "pdf_parser_unavailable",
               "missing_target_title", "arxiv_id_mismatch", "invalid_pdf"}
    attempts = []
    for source in paper.get("fetch_attempted") or []:
        if source not in sources:
            continue
        reason = failures.get(source)
        if source == "unpaywall" and not reason:
            reason = paper.get("fulltext_reason")
        # Exceptions can contain signed URLs or local paths. Only share known codes.
        attempts.append({"source": source, "outcome": reason if reason in reasons else "fetch_failed"})
    if paper.get("fulltext_status") == "deferred":
        attempts.append({"source": "archive", "outcome": "fulltext_budget_exhausted"})
    return attempts


def _manifest(state, index_id):
    row = state.read_artifact(index_id)
    if not row or row.get("type") != "literature_index":
        raise ValueError("literature_index not found")
    manifest = json.loads(row["content"])
    if (not isinstance(manifest, dict) or not isinstance(manifest.get("papers"), list)
            or not all(isinstance(p, dict) for p in manifest["papers"])):
        raise ValueError("index has no paper records")
    return manifest


def _pdf_path(paper):
    from shared.contrib.literature_identity import arxiv_reference, publication_id

    from .archive_papers import _article_dir_name, _article_directory
    from .scihub_fetcher import paper_cache_dir

    if paper.get("fulltext_status") != "downloaded" or not paper.get("pdf_path"):
        raise ValueError("full text unavailable")
    root = Path(paper_cache_dir()).resolve()
    folder = _article_directory(root, paper) / "paper"
    path = Path(paper["pdf_path"]).resolve()
    ref = arxiv_reference(paper)
    if ref.error:
        raise ValueError(ref.error)
    if ref.number and not path.is_relative_to(folder):
        # Old runs used a title or unversioned DOI. Never move those files
        # or let a title collision expose another preprint's evidence.
        legacy = root / _article_dir_name({"title": paper.get("title"), "doi": paper.get("doi")})
        folder = legacy / "paper"
        if path.is_relative_to(folder):
            try:
                saved = json.loads((legacy / "index" / "index.json").read_text(encoding="utf-8"))
                if (not isinstance(saved, dict) or publication_id(saved) != publication_id(paper)
                        or arxiv_reference(saved).identifier != ref.identifier
                        or Path(saved.get("pdf_path") or "").resolve() != path):
                    raise ValueError
            except (TypeError, OSError, ValueError) as exc:
                raise ValueError("legacy PDF identity not confirmed") from exc
    if not path.is_relative_to(folder) or path.suffix.lower() != ".pdf":
        raise ValueError("PDF outside the archived paper directory")
    if paper.get("pdf_sha256"):
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != paper["pdf_sha256"]:
                raise ValueError("archived PDF digest changed")
    return path


def _page(paper, number):
    import fitz
    with fitz.open(_pdf_path(paper)) as doc:
        if not 1 <= number <= len(doc):
            raise ValueError("page outside PDF")
        # Geometric line sorting interleaves the columns of common journal layouts.
        # Preserve the PDF's text-block order for both display and quote verification.
        text = doc[number - 1].get_text()
    digest = hashlib.sha256(text.encode()).hexdigest()
    return text, digest


def _find_pages(paper, phrase, start_page, offset):
    import fitz
    words = phrase.split()
    if not words:
        raise ValueError("find requires a nonempty phrase")
    pattern = re.compile(r"\s+".join(re.escape(word) for word in words), re.IGNORECASE)
    matches = []
    with fitz.open(_pdf_path(paper)) as doc:
        if not 1 <= start_page <= len(doc):
            raise ValueError("page outside PDF")
        for number in range(start_page, len(doc) + 1):
            text = doc[number - 1].get_text()
            match = pattern.search(text, offset if number == start_page else 0)
            if match:
                matches.append({"page": number, "offset": match.start(),
                                "page_text_sha256": hashlib.sha256(text.encode()).hexdigest(),
                                "excerpt": text[max(0, match.start() - 90):match.end() + 180]})
                if len(matches) == 4 and number < len(doc):
                    return {"matches": matches, "next_page": number + 1}
    return {"matches": matches, "next_page": None}


async def read_page(state, index_id: str, paper_index: int, page: int | None = None,
                    offset: int = 0, find: str | None = None, **_):
    try:
        papers = _manifest(state, index_id)["papers"]
        if not 0 <= paper_index < len(papers) or offset < 0:
            raise ValueError("invalid paper index or offset")
        if find is not None:
            result = _find_pages(papers[paper_index], find, 1 if page is None else page, offset)
            for hit in result["matches"]:
                leads = table_leads(state, papers[paper_index], hit["page"], hit["excerpt"], hit["page_text_sha256"])
                if leads:
                    hit["comparison_leads"] = leads
            return {"status": "success", "index_id": index_id, "paper_index": paper_index, **result}
        if page is None:
            raise ValueError("supply a page number or a phrase to find")
        text, digest = _page(papers[paper_index], page)
    except (IndexError, ImportError, ValueError, RuntimeError, OSError) as exc:
        return {"status": "error", "error": str(exc)}
    end = offset + 2200
    leads = table_leads(state, papers[paper_index], page, text[offset:end], digest)
    return {"status": "success", "index_id": index_id, "paper_index": paper_index,
            "page": page, "page_text_sha256": digest, "offset": offset,
            **({"comparison_leads": leads} if leads else {}),
            "next_offset": end if end < len(text) else None, "content": text[offset:end],
            "scope": "PDF page text; curves, colours and graphical legends can be absent."}


def _norm(value):
    return " ".join(value.split()).casefold()


def _printed_quote(quote, text):
    if _passage_match(quote, _norm(text)):
        return True
    # A PDF may split an author's surname across lines. Never remove an
    # inline hyphen, number sign, range delimiter or mathematical operator.
    for join in ("", "-"):
        joined = re.sub(r"(?<=[A-Za-z])-\r?\n(?=[a-z])", join, text)
        if joined != text and _passage_match(quote, _norm(joined)):
            return True
    return False


def _passage_match(value, text):
    # Literal text can begin or end beside punctuation, but not inside a number.
    left = r"(?<![\d.+−-])" if value[:1].isdigit() else ""
    right = r"(?!\d|\.\d|%)" if value[-1:].isdigit() else ""
    return re.search(left + re.escape(value) + right, text)


def _range_supported(value, quote):
    if not value:
        return True
    # In a table each tested level can be separated by its numerical results.
    levels = re.split(r"\s*[,，、]\s*", _norm(value))
    if not all(re.fullmatch(r"[+-]?\d+(?:\.\d+)?%?", v) for v in levels):
        return _passage_match(_norm(value), quote) is not None
    for level in levels:
        match = re.search(r"(?<![\w.+−-])" + re.escape(level) + r"(?!\w|\.\d|%)", quote)
        if match is None:
            return False
        quote = quote[match.end():]
    return True


_GROUP_VALUE = re.compile(r"(?<!\w)([^\W\d_][\w-]*)\s*=\s*([+−-]?\d+(?:\.\d+)?(?:\s*%)?)(?![\d.])")


def _group_conflict(location, quote, text):
    """Check explicit numeric group headers on a page with multiple table settings.

    The quotation must be attributable to one group. A matching number
    elsewhere on the page, especially below the row, is insufficient.
    """
    normalized = " ".join(text.split())
    for setting in _GROUP_VALUE.finditer(location):
        def value(match):
            return match[2].replace(" ", "").replace("−", "-")

        headers = [m for m in _GROUP_VALUE.finditer(normalized)
                   if m[1].casefold() == setting[1].casefold()]
        if len({value(m) for m in headers}) < 2:
            continue
        groups = []
        for i, header in enumerate(headers):
            end = headers[i + 1].start() if i + 1 < len(headers) else len(normalized)
            if _passage_match(quote, normalized[header.start():end].casefold()):
                groups.append(header)
        if len(groups) == 1 and value(groups[0]) != value(setting):
            return f"引文所在分组为 {groups[0][0]}，与填写的条件不一致，请核对表头。"
        if len(groups) > 1:
            return "多个分组含有相同引文，请补充能区分分组的原文。"


def _gap_note(text):
    """Keep a short description of missing evidence, never a second synthesis.

    The question already names the target. Even when a separate quote matches,
    it does not substantiate measurements or conclusions in free-form notes.
    """
    text = text.strip()
    if not re.search(r"\d", text) and re.fullmatch(
        r"(?:No accessible [\w -]+|[\w -]+ (?:unknown|unverified|unreported|not reported|"
        r"unclear|not established)|[\w -]*(?:待核实|待核对|需核实|无法确认|尚不清楚|未知|未确认|不详))[.。]?",
        text, re.I,
    ):
        return re.sub(r"\b(?:was |were )?not reported\b", "unverified", text, flags=re.I)
    return "现有引文不足以回答这个问题，需补充原文位置和对应证据。"


def _check(paper, note):
    result = {key: note.get(key) for key in ("question", "page", "location", "scope", "quote",
                                               "variable_range", "repeat_unit")}
    # Some models fill *every* optional field. Literal placeholders are not
    # experimental conditions and must never hide a correctly located passage.
    for key in ("variable_range", "repeat_unit", "unknown"):
        value = note.get(key) or ""
        if _norm(value) not in {"", "n/a", "无"}:
            result[key] = value
        elif key in result:
            result[key] = None
    # A caption or a subset of a table cannot rule out other conditions.
    # Keep the question, source and literal quote. Report the actual evidence
    # limit, never a model's guess about the unread part of the paper.
    partial = result["scope"] in {"partial_table", "caption_only"}
    if partial:
        result.pop("unknown", None)
    elif result.get("unknown"):
        result["unknown"] = _gap_note(result["unknown"])
    result.update(status="unknown", quote_status="unconfirmed", reason=result.get("unknown") or "")
    if note.get("page_text_sha256"):
        result["page_text_sha256"] = note["page_text_sha256"]
    if result["reason"]:
        if not note.get("page") or not note.get("quote"):
            return result
    try:
        text, digest = _page(paper, note.get("page") or 0)
    except (ImportError, ValueError, RuntimeError, OSError) as exc:
        result["reason"] = result["reason"] or str(exc)
        return result
    result["page_text_sha256"] = note.get("page_text_sha256") or digest
    quote = _norm(note.get("quote") or "")
    location = note.get("reported_location") or result["location"] or ""
    if note.get("page_text_sha256") and note["page_text_sha256"] != digest:
        result["reason"] = "该页已变化，需重新核对"
    elif not result["location"] or not quote or not _printed_quote(quote, text):
        result["reason"] = "原页未定位到该引文或缺少原文位置"
    elif (result["scope"] in {"partial_table", "complete_table"} and
          (conflict := _group_conflict(location, quote, text))):
        result.update(quote_status="located", reported_location=location,
                      location="表格分组待核实", reason=conflict)
    elif result["scope"] not in {"passage", "complete_table", "legend_text"}:
        result["quote_status"] = "located"
        result["reason"] = "仅有片段、图注或不完整表格，待核对完整范围"
    else:
        # Separate a literal match from the investigator's interpretation.
        result["quote_status"] = "located"
        unverified = []
        if not _range_supported(result["variable_range"], quote):
            unverified.append("variable_range")
        if result["repeat_unit"] and not _passage_match(_norm(result["repeat_unit"]), quote):
            unverified.append("repeat_unit")
        if unverified:
            result["unverified_fields"] = unverified
            labels = {"variable_range": "变量范围", "repeat_unit": "重复单位"}
            result["reason"] = "已定位原文，尚未核实" + "和".join(labels[k] for k in unverified)
        if unverified or result.get("unknown"):
            result["passage_located"] = True
        else:
            result["status"] = "quote_located"
    if result.get("unknown") and result["reason"] != result["unknown"]:
        result["reason"] = result["unknown"].rstrip("。") + "。" + result["reason"]
    return result


def unresolved_check(check):
    """A located passage and an unresolved question can coexist."""
    return {key: check[key] for key in ("question", "reason", "page", "location", "scope",
                                       "quote_status", "unverified_fields") if check.get(key)}


def handoff_check(check):
    # Keep the original note in the index for rechecking, but never publish
    # an unsubstantiated measurement as an observed value.
    result = dict(check)
    result.pop("reported_location", None)
    if check["status"] == "unknown" and check.get("quote_status") != "located":
        result["quote"] = None
    for key in ("variable_range", "repeat_unit"):
        if (key in check.get("unverified_fields", ()) or
                (check["status"] == "unknown" and not check.get("passage_located"))):
            result[key] = None
    return result


def evidence_summary(manifest, text, gaps):
    """Separate observations from interpretations when a check is still open.

    Do not try to guess which half of a free-form causal argument depended on
    a missing comparison. Project the independent observations and questions
    instead. A passage on the same page cannot settle a different question.
    """
    papers = manifest["papers"]
    facts, pending = [], []
    for number, paper in enumerate(papers, 1):
        for check in paper.get("claim_checks") or ():
            where = f"[{number}]"
            if check.get("page"):
                where += f" 第 {check['page']} 页"
            if check.get("status") == "quote_located":
                facts.append(f"- {where} 原文摘录  {' '.join(check['quote'].split())}")
            else:
                pending.append(f"- {where} 待核实  {check['question']}")
    if pending:
        return "\n".join(["部分问题缺少完整证据，以下仅列出已定位的原文和待核实的问题。", *facts, *pending])
    if papers and not any(p.get("fulltext_status") == "downloaded" for p in papers):
        return "尚未取得全文。题录或摘要可以提供线索，无法据此判断原文是否做过某项实验。"
    coverage = manifest.get("screening_coverage", {})
    return qualified_text(text, gaps or coverage.get("unscreened") or coverage.get("source_incomplete")
                          or coverage.get("batch_reviewed"))


def _review_summary(manifest, gaps):
    coverage = manifest.get("screening_coverage") or {}
    partial = gaps or coverage.get("unscreened") or coverage.get("source_incomplete") or coverage.get("batch_reviewed") or any(
        c.get("status") == "unknown" for p in manifest["papers"] for c in p.get("claim_checks", ()))
    for field in ("screening", "key_citations"):
        if field in manifest:
            manifest[field] = qualify_notes(manifest[field], partial)
    if manifest.get("screening"):
        manifest["screening"] = [screening_note(row) for row in manifest["screening"]]
    before = manifest.get("synthesis", "")
    after = evidence_summary(manifest, before, gaps)
    if after:
        manifest["synthesis"] = after
    return before != after


def _screening_examples(rows, lines):
    """Retain the complete decision ledger in the index, not in a long synthesis."""
    if sum("batch_id" in r for r in rows) <= 48:
        return rows
    counts, examples, manual = {}, {}, []
    for r in rows:
        if r.get("unmatched_at_review"):
            continue
        if r["decision"] not in ("include", "exclude"):
            manual.append(r)
            continue
        topic = r["topic"]
        counts.setdefault(topic, dict(include=0, exclude=0, adjacent=0))[r["decision"]] += 1
        if r.get("relevance") == "adjacent":
            counts[topic]["adjacent"] += 1
        if "batch_id" not in r:
            manual.append(r)
        else:
            key = topic, r.get("relevance", r["decision"])
            if key not in examples or r.get("inspect") and not examples[key].get("inspect"):
                examples[key] = r
    lines.extend(["## 各专题取舍", "",
                  "同一论文在不同专题分别判断。下列为代表性例子，逐篇理由和初筛依据见阅读索引的 screening 字段。"])
    for topic, tally in counts.items():
        lines.append(f"- {topic}，保留 {tally['include']} 篇，其中 {tally['adjacent']} 篇供对照或背景参考，"
                     f"排除 {tally['exclude']} 篇。")
    lines.append("")
    return manual + list(examples.values())


def _render(report_name, manifest):
    from .survey_writing import render_guide
    lines = [f"# {report_name}", ""]
    if manifest.get("synthesis"):
        lines.extend([manifest["synthesis"], ""])
    lines.extend(render_coverage(manifest.get("screening_coverage")))
    if failures := manifest.get("screening_failures"):
        if "invalid_rows" in failures:
            lines.append(f"有 {failures['invalid_rows']} 条初筛记录未通过编号、原文片段或取舍理由检查，仍待核对。")
        if errors := [k for k in failures if k != "invalid_rows"]:
            lines.extend(render_screening_errors(errors))
    for row in _screening_examples(manifest.get("screening", []), lines):
        flag = "，尚未对应已送达的单篇记录" if row.get("unmatched_at_review") else ""
        if row.get("batch_id"):
            flag = {"adjacent": "，对照或背景", "direct": "，初筛相关"}.get(row.get("relevance"), "，初筛")
            if row.get("inspect"):
                flag = "，建议优先查原文"
        lines.append(f"- {row['topic']} · {row['candidate']}（{row['decision']}{flag}）  {row['reason']}")
        if row.get("batch_id") and row.get("support"):
            support = row["support"]
            lines.append(f"  对象 · {support['subject']}　方法 · {support['method']}　目标 · {support['objective']}")
        elif row.get("batch_id") and row.get("evidence"):
            source = "题名" if row["evidence_field"] == "title" else "摘要片段"
            lines.append(f"  {source} · {row['evidence']}")
        if row.get("remaining"):
            lines.append("  尚待筛选：" + row["remaining"])
    if manifest.get("screening"):
        lines.append("")
    for lead in manifest.get("key_citations", []):
        lines.extend([f"- {lead['label']}（{lead['decision']}）· {lead['question']}",
                      f"  引自 {lead['source']} 第 {lead['source_page']} 页 {lead['location']} · {lead['quote']}",
                      f"  {lead['reason']}", ""])
        if ref := lead.get("reference_entry"):
            lines.extend([f"  原文第 {ref['page']} 页参考文献，供独立补查  {ref['text']}", ""])
    for paper in manifest["papers"]:
        identifier = paper.get("doi") or paper.get("url") or paper.get("fulltext_url") or "未知"
        lines += [f"## {paper.get('title') or 'Untitled'}", "",
                  f"来源：{identifier} · 阅读状态：{reading_state(paper)}", ""]
        if paper.get("fulltext_status") != "downloaded":
            for attempt in standard_attempts(paper):
                lines.append(f"- 全文获取 {attempt['source']}（{attempt['outcome']}）")
            for attempt in public_attempts(paper):
                lines.append(f"- 全文补查 {attempt['url']}（{attempt['outcome']}）")
                for number, route in enumerate(attempt.get("routes", ()), 1):
                    path = {"direct": "直连", "proxy": "经代理"}.get(route.get("route"), "连接")
                    lines.append(f"  - 第 {number} 次{path} {route.get('address', '')}（{route['outcome']}）")
        for check in paper.get("claim_checks", []):
            lines.append(f"- {check['question']}")
            if check.get("quote_status") == "located" or check["status"] == "quote_located" or check.get("passage_located"):
                lines.append(f"  PDF 第 {check['page']} 页，{check['location']}：{check['quote']}")
                verified = handoff_check(check)
                for key, label in (("variable_range", "变量范围"), ("repeat_unit", "重复单位")):
                    if verified.get(key):
                        lines.append(f"  {label}：{verified[key]}")
            if check["status"] == "unknown":
                lines.append("  待核实：" + check["reason"])
        lines.append("")
    return "\n".join(lines + render_guide(manifest))


def _managed_revision(state, artifact_id, record):
    if (not record or record["produced_by_run_id"] != state.run_id
            or sha256_text(record["content"]) != record["content_hash"]):
        return False
    frozen = state.latest_frozen_artifact(artifact_id)
    return not frozen or frozen["version"] != record["version"]


def _write_review(state, name, index_id, manifest, metadata):
    """Write the source first, then all its projections. No other run's reports."""
    previous = state.read_artifact(index_id)
    body = json.dumps(manifest, ensure_ascii=False)
    if (previous and previous["name"] == name and previous["content"] == body
            and previous["metadata"] == metadata):
        source_id = index_id
    else:
        source_id = state.save_artifact(artifact_type="literature_index", name=name,
                                        content=body, metadata=metadata)["id"]
    text = _render(name, manifest)
    report = state.save_artifact(artifact_type="survey_report", name=name,
                                 content=text, metadata={"reading_index": source_id})
    for draft in metadata.get("alternate_drafts", []):
        other = state.read_artifact(draft["id"])
        if not _managed_revision(state, draft["id"], other) or other["type"] != "survey_report":
            continue
        if (other["content_hash"] == draft["content_hash"] or
                other["metadata"].get("review_alias") == source_id):
            state.save_artifact(artifact_type="survey_report", name=other["name"], content=text,
                                metadata={"reading_index": source_id, "review_alias": source_id})
    from .finalize_evidence_package import refresh_bound_packages
    updated = refresh_bound_packages(state, source_id, manifest)
    return {"reading_index": source_id, "report": report["id"], "updated_packages": updated}


def _update_coverage(state, manifest, stop=None, pool=None):
    if stop is None:
        stop = manifest.get("screening_coverage", {}).get("reported_stop")
    pool = pool or CandidatePool(state)
    pool.refresh_screening(manifest)
    coverage = pool.coverage(manifest.get("screening", ()), stop)
    if coverage:
        manifest["screening_coverage"] = coverage
        return {k: v for k, v in coverage.items() if k != "topics"}


def synchronize_review(state, index_id, manifest, *, stop=None, pool=None, aliases=()):
    """Reconcile a managed review before handoff, including a later generic edit.

    A manual file edit outside the version store or an unrelated report is
    never replaced. A recorded rewrite remains readable by id and version.
    """
    index = state.read_artifact(index_id)
    meta = dict(index.get("metadata") or {})
    if not meta.get("managed_review") or not _managed_revision(state, index_id, index):
        return
    name = index["name"]
    entry = next((r for r in state.list_artifacts("survey_report", own_only=True)
                  if r["name"] == name), None)
    if not entry:
        return
    report = state.read_artifact(entry["id"])
    if not _managed_revision(state, entry["id"], report):
        return
    bound = report["metadata"].get("reading_index")
    if bound and bound != index_id:
        return
    drafts = {d["id"]: d for d in meta.get("alternate_drafts", [])}
    for artifact_id, revision in ([(entry["id"], report)] if not bound else []) + list(aliases):
        if not _managed_revision(state, artifact_id, revision) or revision["metadata"].get("reading_index"):
            continue
        # A new citation in the draft still needs independent evidence.
        draft = {"id": artifact_id, "version": revision["version"], "content_hash": revision["content_hash"]}
        if artifact_id == entry["id"]:
            meta["survey_draft"] = draft
        else:
            drafts[artifact_id] = draft
        review = dict(manifest, synthesis=revision["content"])
        update_citations(state, review, [], _check)
        if review.get("key_citations"):
            manifest["key_citations"] = review["key_citations"]
    if drafts:
        meta["alternate_drafts"] = list(drafts.values())
    for paper in manifest["papers"]:
        if paper.get("claim_checks"):
            paper["claim_checks"] = [_check(paper, c) for c in paper["claim_checks"]]
            paper["reading_state"] = reading_state(paper)
    gaps = update_citations(state, manifest, [], _check)
    _update_coverage(state, manifest, stop, pool)
    _review_summary(manifest, gaps)
    if (bound and meta == index["metadata"] and report["content"] == _render(name, manifest)
            and json.loads(index["content"]) == manifest):
        return
    return _write_review(state, name, index_id, manifest, meta)


def _next_screening_action(stats, index_id, name):
    # The per-call time window is distinct from the user's overall budget.
    # Reuse the saved index only after real progress. A blocked service or
    # repeatedly invalid rows must not send the agent into a retry loop.
    if stats and stats.get("recorded") and set(stats.get("errors", ())) <= {"time_limit"}:
        return {"tool": "save_literature_reading",
                "args": {"index_id": index_id, "name": name, "checks": [], "screening_stop": "in_progress"}}
    return {"tool": "read_literature_candidates",
            "args": {"search_id": "next", "index_id": index_id, "limit": 30}}


async def extend_survey(state):
    """Follow a later search only for an unambiguous, active survey in this run."""
    from core.tool_request import current_binding
    from .survey_screening import screen

    if not current_binding() or not hasattr(state, "list_artifacts"):
        return
    indexes = [row["id"] for row in state.list_artifacts("literature_index", own_only=True)
               if (state.read_artifact(row["id"]) or {}).get("metadata", {}).get("managed_review")]
    if len(indexes) != 1:
        return
    index_id = indexes[0]
    index = state.read_artifact(index_id)
    if not _managed_revision(state, index_id, index):
        return
    manifest = _manifest(state, index_id)
    if manifest.get("screening_coverage", {}).get("reported_stop") == "budget_exhausted":
        return
    pool = CandidatePool(state)
    stats = await screen(state, pool, manifest, manifest.get("screening_scope", "auto"))
    if not stats or (state.read_artifact(index_id) or {}).get("version") != index["version"]:
        return
    if synchronize_review(state, index_id, manifest, pool=pool):
        update = dict(stats, unscreened=manifest["screening_coverage"]["unscreened"])
        if update["unscreened"]:
            update["next_call"] = _next_screening_action(stats, index_id, index["name"])
        return update


async def save_reading(state, index_id: str, name: str, checks: list[dict],
                       synthesis: str | None = None, screening: list[dict] | None = None,
                       key_citations: list[dict] | None = None, screening_stop: str | None = None,
                       screening_scope: str | None = None, **_):
    try:
        manifest = _manifest(state, index_id)
        if synthesis is not None:
            if not isinstance(synthesis, str):
                raise ValueError("synthesis must be text")
            manifest["synthesis"] = synthesis
        pool = CandidatePool(state)
        if screening is not None:
            manifest["screening"] = pool.decisions(manifest.get("screening", ()), screening)
        papers = manifest["papers"]
        grouped = [{} for _ in papers]
        for i, paper in enumerate(papers):
            for prior in paper.get("claim_checks") or []:
                grouped[i][prior["question"]] = prior
        for note in checks:
            i = note["paper_index"]
            if not 0 <= i < len(papers) or not str(note.get("question") or "").strip():
                raise ValueError("invalid paper index or missing question")
            grouped[i][note["question"]] = note
        for paper, notes in zip(papers, grouped):
            paper["claim_checks"] = [_check(paper, note) for note in notes.values()]
            paper["reading_state"] = reading_state(paper)
        gaps = update_citations(state, manifest, key_citations, _check)
        from .survey_screening import multi_topic, screen
        if screening_scope is not None:
            if screening_scope not in ("auto", "selected", "all"):
                raise ValueError("invalid screening_scope")
            manifest["screening_scope"] = screening_scope
        batch_result = None
        stop = screening_stop or manifest.get("screening_coverage", {}).get("reported_stop")
        if stop != "budget_exhausted":
            batch_result = await screen(state, pool, manifest, manifest.get("screening_scope", "auto"))
        progress = _update_coverage(state, manifest, screening_stop, pool)
        summary_changed = _review_summary(manifest, gaps)
    except (KeyError, TypeError, ValueError) as exc:
        return {"status": "error", "error": str(exc)}
    index = state.read_artifact(index_id)
    meta = dict(index["metadata"]) if index["name"] == name else {}
    meta.update(paper_count=len(papers), source_index=index_id, managed_review=True)
    saved = _write_review(state, name, index_id, manifest, meta)
    if progress and progress["unscreened"]:
        # The output may be a new index. Only the caller needs a continuation;
        # never put an executable instruction in the downstream evidence.
        progress["next_call"] = _next_screening_action(batch_result, saved["reading_index"], name)
        if (manifest.get("screening_scope") == "selected" and stop != "budget_exhausted"
                and state.hook_state.get("_request_mode", "landscape") == "landscape" and multi_topic(pool)):
            progress["scope_guidance"] = (
                "Only a subset was screened. If the user limited the sample, keep that limit and disclose "
                "the count. Otherwise follow next_call now. A short report or a request to explain key choices "
                "does not limit title and abstract screening.")
            progress["next_call"] = {"tool": "save_literature_reading",
                                     "args": {"index_id": saved["reading_index"], "name": name, "checks": [],
                                              "screening_scope": "auto", "screening_stop": "in_progress"}}
    return {"status": "success", **saved, "summary_qualified": summary_changed, "screening_progress": progress,
            **({"model_review": batch_result} if batch_result else {}),
            "citation_gaps": [{k: r[k] for k in ("label", "query", "reason", "question", "source_page",
                                                  "reference_entry") if k in r} for r in gaps],
            "unresolved": [{"paper_index": i, **unresolved_check(c)}
                           for i, p in enumerate(papers) for c in p["claim_checks"] if c["status"] == "unknown"]}


_coordinates = {"index_id": {"type": "string"}, "paper_index": {"type": "integer", "minimum": 0},
                "page": {"type": "integer", "minimum": 1}}
register_tool(ToolDefinition(
    name="read_literature_page",
    description="Supply a literal phrase to find its first occurrence on each matching PDF page, or a one-based page "
                "number to read text. Use the returned page and offset for exact readback.",
    parameters_schema={"type": "object", "properties": {**_coordinates, "offset": {"type": "integer", "minimum": 0},
                       "find": {"type": "string"}}, "required": ["index_id", "paper_index"]},
    allowed_node_types=["literature"], risk_level="low",
), read_page)

register_tool(ToolDefinition(
    name="save_literature_reading",
    uses_request_model=True,
    description="Re-read cited PDF pages, save a literature_index and a survey_report from the same facts and gaps. "
                "Copy a short continuous quote from one page, with no omissions or paraphrasing. "
                "Use a separate question with unknown for missing measurements, unread legends or conflicting notes. "
                "A located quote supports only what the specified passage says.",
    parameters_schema={"type": "object", "properties": {
        "index_id": _coordinates["index_id"], "name": {"type": "string"},
        "synthesis": {"type": "string", "description": "Current scientific answer, including uncertainty; updates the previous synthesis."},
        "key_citations": {"type": "array", "description": "Only when paper A cites a different paper B. "
                          "Use A's paper_index, page and quote. label must appear in the quote. "
                          "Use B's title, author, year and DOI. Put A's own results in checks only. "
                          "Copy exactly the question string from B's checks entry for the same claim. "
                          "Record include/exclude/unknown and reason.",
                          "items": {"type": "object", "properties": {
                              "paper_index": _coordinates["paper_index"], "page": _coordinates["page"],
                              "decision": {"type": "string", "enum": ["include", "exclude", "unknown"]},
                              "quote": {"type": "string", "maxLength": 900},
                              "year": {"type": "integer"},
                              **{k: {"type": "string"} for k in ("label", "title", "author", "doi", "location",
                                                                    "question", "reason", "page_text_sha256")}},
                              "required": ["paper_index", "page", "location", "quote", "label", "question",
                                           "decision", "reason"]}},
        "screening_scope": {"type": "string", "enum": ["auto", "all", "selected"],
                            "description": "For surveys, review remaining titles and available abstracts with the "
                            "current model in batches. auto does this for multiple named topics. all includes a "
                            "single topic. Use selected only for a focused lookup or a user-limited sample. "
                            "A brief survey still uses auto, even if you read only a few full texts."},
        "screening_stop": {"type": "string", "enum": ["budget_exhausted", "in_progress"],
                           "description": "Only mark budget_exhausted when the requested screening budget is spent."},
        "screening": {"type": "array", "description": "Use include or exclude with a reason per reviewed paper. "
                      "Use exact candidate title or DOI, or search_id and candidate_index for a delivered row. "
                      "Group notes are rechecked per paper in a batch review.",
                      "items": {"type": "object", "properties": {
                          **{key: {"type": "string"} for key in
                             ("topic", "candidate", "decision", "reason", "remaining", "search_id")},
                          "candidate_index": {"type": "integer", "minimum": 0},
                          "candidate_indexes": {"type": "array", "minItems": 1,
                                                "items": {"type": "integer", "minimum": 0}}},
                          "required": ["topic", "decision", "reason"]}},
        "checks": {"type": "array", "items": {"type": "object", "properties": {
            "paper_index": _coordinates["paper_index"], "page": _coordinates["page"],
            "question": {"type": "string"}, "location": {"type": "string"},
            "page_text_sha256": {"type": "string", "description": "Optional page digest from read_literature_page."},
            "scope": {"type": "string", "enum": ["passage", "complete_table", "legend_text", "partial_table", "caption_only"]},
            "quote": {"type": "string", "maxLength": 900},
            "variable_range": {"type": "string", "description": "Only levels present in this quote, verbatim or comma-separated. Omit if inapplicable or unknown. Put explanations in synthesis."},
            "repeat_unit": {"type": "string", "description": "Exact phrase in the quoted passage, without explanation. Omit if inapplicable."},
            "unknown": {"type": "string", "description": "Only name the missing evidence. Put measurements in "
                        "separate checks with a page and literal quote. Omit when the question is answered. "
                        "For captions and partial tables, put the missing condition in the question. Check other "
                        "tables and sensitivity analyses before drawing conclusions about the tested range."}},
            "required": ["paper_index", "question"]}}}, "required": ["index_id", "name", "checks"]},
    allowed_node_types=["literature"], risk_level="low",
), save_reading)
