"""Structured finalization for targeted literature lookups."""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any
from urllib.parse import quote

import httpx

from core.state import State
from core.tool_registry import ToolDefinition, register_tool
from shared.contrib.literature_identity import arxiv_reference, normalize_doi, normalize_title
from .reference_metadata import compare_reference_metadata


def _preprint_key(paper):
    """Versioned arXiv links often lose the version suffix in the handoff."""
    ref = arxiv_reference(paper)
    if ref.number and not ref.version and paper.get("verified_arxiv_id"):
        printed = arxiv_reference({"arxiv_id": paper["verified_arxiv_id"]})
        if printed.number == ref.number:
            return printed.number, printed.version
    return ref.number, ref.version


def _reading_match(paper, indexed, sources):
    source = indexed.find(paper)
    arxiv, version = _preprint_key(paper)
    if not arxiv:
        return source
    # Never let a similar title transfer a quotation from a different
    # preprint or an explicitly different version of the same preprint.
    if source and not _preprint_key(source)[0]:
        return source
    matches = []
    for row in sources:
        identifier, other_version = _preprint_key(row)
        if identifier != arxiv or (version and version != other_version):
            continue
        if paper.get("doi") and row.get("doi") and normalize_doi(paper["doi"]) != normalize_doi(row["doi"]):
            continue
        if paper.get("title") and row.get("title"):
            titles = {re.sub(r"\s+:", ":", normalize_title(p["title"])) for p in (paper, row)}
            if len(titles) > 1 and source is not row:
                continue
        matches.append(row)
    return matches[0] if len(matches) == 1 else None


def _json_list(raw: str | list, field: str) -> tuple[list[Any] | None, str | None]:
    try:
        value = raw if isinstance(raw, list) else json.loads(raw or "[]")
    except Exception as exc:
        return None, f"{field} 必须是 JSON 数组: {exc}"
    if not isinstance(value, list):
        return None, f"{field} 必须是 JSON 数组"
    return value, None


def _has_stable_identifier(paper: Any) -> bool:
    if not isinstance(paper, dict):
        return False
    doi = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", str(paper.get("doi") or "").strip(), flags=re.I)
    if re.match(r"^10\.\d{4,9}/\S+$", doi, flags=re.I):
        return True
    for field in ("url", "arxiv_url", "source_url"):
        if re.match(r"^https?://\S+$", str(paper.get(field) or "").strip(), flags=re.I):
            return True
    arxiv_id = str(paper.get("arxiv_id") or "").strip()
    if re.match(r"^(?:\d{4}\.\d{4,5}|[a-z.-]+/\d{7})(?:v\d+)?$", arxiv_id, flags=re.I):
        paper["url"] = "https://arxiv.org/abs/" + arxiv_id
        return True
    return False


_DOI_AUDIT_MAX_SECONDS = 18
_DOI_AUDIT_PER_REQUEST_SECONDS = 6
_DOI_AUDIT_CONCURRENCY = 3


def _official_year(record: dict) -> int | None:
    # The journal issue year takes precedence over an earlier preprint/online date.
    for field in ("published-print", "published-online", "published", "issued"):
        parts = (record.get(field) or {}).get("date-parts") or []
        if parts and parts[0]:
            try:
                return int(parts[0][0])
            except (TypeError, ValueError):
                continue
    return None


async def _fetch_crossref_record(client: httpx.AsyncClient, doi: str) -> dict | None:
    try:
        response = await client.get(
            "https://api.crossref.org/works/" + quote(doi, safe="/"),
            timeout=_DOI_AUDIT_PER_REQUEST_SECONDS,
        )
        if response.status_code != 200:
            return None
        return response.json().get("message") or None
    except (httpx.HTTPError, ValueError):
        return None


async def _audit_doi_metadata(papers: list[Any]) -> dict[str, int]:
    """Bounded DOI check; never silently label an unchecked field as verified."""
    doi_to_papers: dict[str, list[dict]] = {}
    for paper in papers:
        if not isinstance(paper, dict):
            continue
        raw = str(paper.get("doi") or "").strip()
        doi = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", raw, flags=re.I).lower()
        if doi.startswith("10."):
            doi_to_papers.setdefault(doi, []).append(paper)
        else:
            paper["metadata_verification"] = {"status": "no_doi"}

    counts = {"verified": 0, "corrected_year": 0, "title_mismatch": 0,
              "unverified": 0, "no_doi": sum(
                  isinstance(p, dict)
                  and p.get("metadata_verification", {}).get("status") == "no_doi"
                  for p in papers
              )}
    if not doi_to_papers:
        return counts

    semaphore = asyncio.Semaphore(_DOI_AUDIT_CONCURRENCY)
    async with httpx.AsyncClient(headers={"User-Agent": "SurveyHarness/1.0 (literature DOI audit)"}) as client:
        async def fetch(doi: str) -> dict | None:
            async with semaphore:
                return await _fetch_crossref_record(client, doi)

        tasks = {doi: asyncio.create_task(fetch(doi)) for doi in doi_to_papers}
        done, pending = await asyncio.wait(tasks.values(), timeout=_DOI_AUDIT_MAX_SECONDS)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        for doi, group in doi_to_papers.items():
            task = tasks[doi]
            record = None
            if task in done and not task.cancelled():
                try:
                    record = task.result()
                except Exception:
                    pass
            titles = (record or {}).get("title") or [""]
            raw_title = titles[0] if isinstance(titles, list) else titles
            official_year = _official_year(record or {})
            for paper in group:
                fact = compare_reference_metadata(
                    {"title": str(paper.get("title") or "")}, {"title": str(raw_title)})
                if not record or fact["status"] == "unavailable":
                    status = {"status": "unverified", "source": "crossref"}
                elif fact["status"] == "mismatch":
                    status = {"status": "title_mismatch", "source": "crossref",
                              "official_title": raw_title}
                else:
                    status = {"status": "verified", "source": "crossref"}
                    if official_year is not None:
                        previous_year = paper.get("year")
                        if str(previous_year or "") != str(official_year):
                            paper["year"] = official_year
                            status.update({"status": "corrected_year",
                                           "original_year": previous_year,
                                           "official_year": official_year})
                paper["metadata_verification"] = status
                paper["metadata_verification"]["identity_fact"] = fact
                counts[status["status"]] += 1
    return counts


def _check_survey(state, content, index, manifest):
    """A later, free-form revision can mention a lead absent from the original notes."""
    from .citation_review import update_citations
    from .reading import _check, _render

    content.pop("survey", None)
    for entry in state.list_artifacts("survey_report", own_only=True):
        if entry["name"] != index["name"]:
            continue
        report = state.read_artifact(entry["id"])
        bound = (report.get("metadata") or {}).get("reading_index")
        if bound and bound != content["reading_index_id"]:
            continue
        linked = report["content"].strip() == _render(entry["name"], manifest).strip()
        content["survey"] = {"id": entry["id"], "content_hash": report["content_hash"],
                             "version": report["version"],
                             "alignment": "generated_from_index" if linked else "separate_text"}
        if draft := index["metadata"].get("survey_draft"):
            content["survey"]["draft"] = draft
        if aliases := index["metadata"].get("alternate_drafts"):
            content["survey"]["alternate_drafts"] = aliases
        if not linked:
            # Personal edits stay intact. Treat new mentions as leads only.
            review = dict(manifest, synthesis=report["content"],
                          key_citations=[dict(row) for row in manifest.get("key_citations", [])])
            update_citations(state, review, [], _check)
            return review
        break
    return manifest


def _missing_text_reason(ordinary, attempts):
    # Downstream readers have a short reason and a pointer back to the full
    # per-address history. Keep the same ordering as the survey.
    failures = [a["source"] + " " + a["outcome"] for a in ordinary]
    for attempt in attempts:
        routes = attempt.get("routes")
        if routes:
            failures.extend(r["outcome"] for r in routes)
        else:
            failures.append(attempt["outcome"])
    return "未获得可核对的全文" + ("。依次尝试 " + "、".join(failures) if failures else "")


def _confirm_excluded_doi(item, topic, manifest):
    """Keep a DOI written after the title out of title normalization.

    A hyphen is significant in a DOI. Promote the given identifier only
    when the same screened exclusion confirms both title and identifier.
    """
    if item.get("doi") or not isinstance(item.get("title"), str):
        return
    match = re.search(r"[(（]\s*(?:doi\s*[:：]\s*|https?://(?:dx\.)?doi\.org/)"
                      r"(10\.\d{4,9}/[^\s()（）]+)\s*[)）]\s*$", item["title"], re.I)
    if not match:
        return
    title = normalize_title(item["title"][:match.start()])
    doi = normalize_doi(match[1])
    for row in manifest.get("screening", []):
        if (row.get("decision") == "exclude" and row.get("search_id") and not row.get("unmatched_at_review")
                and (not topic or row.get("topic") == topic) and normalize_doi(row.get("identity")) == doi
                and title and normalize_title(row.get("candidate")) == title):
            item["doi"] = doi
            return


def _apply_reading(state, content, manifest):
    """Join in both directions and replace only the gaps derived from this index."""
    from shared.contrib.literature_identity import PublicationIdentityIndex, paper_identity
    from .public_copy import evidence_url
    from .reading import (evidence_summary, handoff_check, public_attempts, reading_state,
                          standard_attempts, unresolved_check)

    record = state.read_artifact(content["reading_index_id"])
    content["reading_index_version"] = record.get("version")
    content["reading_index_hash"] = record.get("content_hash")
    manifest = _check_survey(state, content, record, manifest)
    generated, accounted = [], set()
    indexed = PublicationIdentityIndex()
    for source in manifest["papers"]:
        indexed.remember(source)
    for paper in content["included_papers"]:
        # Never transfer the caller's own verification labels across a failed join.
        for key in ("reading_state", "claim_checks", "standard_attempts", "public_copy_attempts",
                    "fulltext_url", "doi_source", "full_text", "fulltext", "fulltext_status", "key_pages"):
            paper.pop(key, None)
        source = _reading_match(paper, indexed, manifest["papers"])
        checks = (source or {}).get("claim_checks") or []
        if not checks or any(c["status"] == "unknown" for c in checks):
            # A free-form role or finding can contain the same unsupported
            # inference that was just removed from the overall synthesis.
            for key in ("role", "finding", "findings", "conclusion", "summary", "claim", "claims", "evidence"):
                paper.pop(key, None)
        if source is None:
            generated.append({"paper": paper_identity(paper) or paper.get("url"),
                              "reason": "阅读索引中没有可唯一匹配的记录"})
        else:
            accounted.add(paper_identity(source))
            paper["reading_state"] = reading_state(source)
            paper["claim_checks"] = [handoff_check(c) for c in source.get("claim_checks", [])]
            for key in ("fulltext_url", "doi_source"):
                if source.get(key):
                    paper[key] = evidence_url(source[key])
            attempts = public_attempts(source)
            ordinary = standard_attempts(source)
            if ordinary:
                paper["standard_attempts"] = ordinary
            if attempts:
                paper["public_copy_attempts"] = attempts
            if source.get("fulltext_status") != "downloaded":
                generated.append({"paper": paper_identity(paper), "reason": _missing_text_reason(ordinary, attempts),
                                  "standard_attempts": ordinary, "attempts": attempts})
            for check in paper["claim_checks"]:
                if check["status"] == "unknown":
                    generated.append({"paper": paper_identity(paper), **unresolved_check(check)})
    excluded = set()
    for row in content["excluded_papers"]:
        if isinstance(row, dict):
            item = row.get("paper", row)
            if isinstance(item, dict) and row.get("reason"):
                _confirm_excluded_doi(item, row.get("topic") or item.get("topic"), manifest)
                source = _reading_match(item, indexed, manifest["papers"])
                if source is not None:
                    excluded.add(paper_identity(source))
    citations = manifest.get("key_citations", [])
    for lead in citations:
        target = lead.get("target")
        decision = lead["decision"]
        reason = ""
        if decision == "unknown":
            reason = lead["reason"]
        elif decision == "include" and target not in accounted:
            reason = "阅读记录要求纳入，证据包未列入对应论文"
        elif decision == "exclude" and target not in excluded:
            reason = "阅读记录要求排除，证据包缺少对应的排除理由"
        elif target in accounted and target in excluded:
            reason = "同一论文同时出现在纳入与排除记录"
        if reason:
            generated.append({"paper": target or lead["label"], "label": lead["label"],
                              "source": lead["source"], "source_page": lead["source_page"],
                              "question": lead["question"], "reason": reason})
    # Include checked material omitted from both lists, even when a citation
    # was not explicitly flagged. Do not require the entire search pool.
    key_targets = {row.get("target") for row in citations}
    for paper in manifest["papers"]:
        key = paper_identity(paper)
        if paper.get("claim_checks") and key not in accounted | excluded | key_targets:
            generated.append({"paper": key, "reason": "已阅读的论文尚未说明纳入或排除理由",
                              "questions": [r["question"] for r in paper["claim_checks"]]})
    for key in ("screening", "key_citations", "screening_coverage", "screening_failures"):
        if manifest.get(key):
            content[key] = manifest[key]
        else:
            content.pop(key, None)
    content["unknowns"].extend(generated)
    _explain_coverage(content)
    summary = manifest.get("synthesis") or content["evidence_summary"]
    content["evidence_summary"] = evidence_summary(manifest, summary, generated)


def _explain_coverage(content):
    from .citation_review import qualified_text
    coverage = content.get("screening_coverage")
    if coverage and (coverage["unscreened"] or coverage["source_incomplete"]):
        parts = []
        if coverage["unscreened"]:
            parts.append(f"{coverage['unscreened']} 条未筛选，其中 {coverage['unseen']} 条未送达，"
                         f"{coverage['awaiting_decision']} 条已送达但待判断")
        if coverage["source_incomplete"]:
            parts.append("部分来源未完成")
        content["evidence_summary"] = qualified_text(content["evidence_summary"], True)
        content["unknowns"].append({"reason": "。".join(parts),
                                    "unscreened": coverage["unscreened"], "status": coverage["status"]})


def _store_package(state, name, content, user_gap_count):
    from .citation_review import qualify_notes, screening_note
    # Unknowns and dispositions also go directly to downstream nodes, even
    # when the main summary was generated from verified excerpts.
    for key in ("unknowns", "excluded_papers", "included_papers"):
        content[key] = qualify_notes(content[key], bool(content["unknowns"]))
    content["excluded_papers"] = [screening_note(row) for row in content["excluded_papers"]]
    metadata = {"mode": content["mode"], "included_count": len(content["included_papers"]),
                "excluded_count": len(content["excluded_papers"]), "unknown_count": len(content["unknowns"]),
                "advisories": content["advisories"], "metadata_audit": content["metadata_audit"],
                "manual_unknown_count": user_gap_count}
    if content.get("reading_index_id"):
        metadata["reading_index"] = content["reading_index_id"]
    return state.save_artifact(artifact_type="literature_evidence_package", name=name,
                               content=json.dumps(content, ensure_ascii=False, indent=2), metadata=metadata)


def refresh_bound_packages(state, index_id, manifest, *, pool=None, stop=None):
    """Refresh only typed packages written here by this run, with no further network work."""
    from .reading import _managed_revision

    updated = []
    for item in state.list_artifacts("literature_evidence_package", own_only=True):
        record = state.read_artifact(item["id"])
        if not _managed_revision(state, item["id"], record):
            continue
        meta = record.get("metadata") or {}
        if meta.get("reading_index") != index_id or "manual_unknown_count" not in meta:
            continue
        content = json.loads(record["content"])
        if content.get("reading_index_id") != index_id:
            continue
        count = meta["manual_unknown_count"]
        content["unknowns"] = content["unknowns"][:count]
        if index_id:
            _apply_reading(state, content, manifest)
        elif pool and (coverage := pool.coverage(content.get("screening", ()), stop)):
            content["screening_coverage"] = coverage
            _explain_coverage(content)
        else:
            continue
        if content != json.loads(record["content"]):
            saved = _store_package(state, item["name"], content, count)
            updated.append(saved["id"])
    return updated


async def _finalize_evidence_package(
    state: State,
    name: str,
    queries_json: str,
    included_papers_json: str,
    evidence_summary: str,
    excluded_papers_json: str = "[]",
    unknowns_json: str = "[]",
    reading_index_id: str = "",
    **_: Any,
) -> dict:
    """Save the mandatory compact artifact for targeted_lookup mode."""
    mode = state.hook_state.get("_request_mode")
    # 「只在三种模式下可用」模式适用域闸已删（判决拆除批 3w，
    # finalize_evidence_package.py:34 档一：事前审批链不是科学）。
    if not name.strip():
        return {"status": "error", "error": "name 必填"}

    parsed = {}
    for field, raw in (("queries", queries_json), ("included_papers", included_papers_json),
                       ("excluded_papers", excluded_papers_json), ("unknowns", unknowns_json)):
        value, error = _json_list(raw, field)
        if error:
            return {"status": "error", "error": error}
        parsed[field] = value

    # L-OB1 空结果披露（判决拆除批 3w，finalize_evidence_package.py:49 降格）：
    # 意图是 S2 本身——空结果也要说清查了什么、为什么没有纳入。照存盘，
    # 缺说明如实记进 advisories 随包走，不再拒绝收尾。
    advisories: list[str] = []
    # evidence_summary 空同属空结果披露义务（判决拆除三波，:38 降格）：
    # 照存盘、如实记 advisory 随包走，不再拒绝收尾。
    if not evidence_summary.strip():
        advisories.append(
            "evidence_summary 为空——没有证据时也要明确写「证据不足」以及查了什么"
            "（空结果披露义务）"
        )
    anchored = []
    unanchored = []
    for paper in parsed["included_papers"]:
        (anchored if _has_stable_identifier(paper) else unanchored).append(paper)
    if unanchored:
        parsed["included_papers"] = anchored
        parsed["excluded_papers"].extend(
            {"paper": paper, "reason": "missing_doi_or_stable_url"} for paper in unanchored
        )
        advisories.append(f"{len(unanchored)} 篇缺少 DOI 或稳定原文链接，已移出纳入清单")
    if not parsed["included_papers"] and not parsed["unknowns"]:
        advisories.append(
            "included_papers 为空且未填写 unknowns——空结果披露义务：补写查了哪些"
            "查询、为什么没有可纳入的论文（unknowns 是它的落点）"
        )

    if reading_index_id:
        from .reading import _manifest, synchronize_review
        try:
            manifest = _manifest(state, reading_index_id)
        except (TypeError, ValueError) as exc:
            return {"status": "error", "error": str(exc)}
    metadata_audit = await _audit_doi_metadata(parsed["included_papers"])
    if metadata_audit["unverified"] or metadata_audit["title_mismatch"]:
        advisories.append(
            "部分 DOI 未能核验或题名不匹配；不得将这些条目标为已核实："
            + json.dumps(metadata_audit, ensure_ascii=False)
        )

    content = {
        "schema_version": 1,
        "mode": mode or "targeted_lookup",
        "queries": parsed["queries"],
        "included_papers": parsed["included_papers"],
        "excluded_papers": parsed["excluded_papers"],
        "evidence_summary": evidence_summary.strip(),
        "reading_index_id": reading_index_id or None,
        "unknowns": parsed["unknowns"],
        "advisories": advisories,
        "metadata_audit": metadata_audit,
    }
    user_gap_count = len(content["unknowns"])
    if reading_index_id:
        synchronize_review(state, reading_index_id, manifest)
        _apply_reading(state, content, manifest)
    if "screening_coverage" not in content:
        from .candidate_review import CandidatePool
        if coverage := CandidatePool(state).coverage(content.get("screening", ())):
            content["screening_coverage"] = coverage
            _explain_coverage(content)
    artifact = _store_package(state, name.strip(), content, user_gap_count)
    result = {"status": "success", "artifact_id": artifact["id"],
              "included_count": len(parsed["included_papers"]),
              "unknown_count": len(parsed["unknowns"]),
              "metadata_audit": metadata_audit}
    if advisories:
        result["advisories"] = advisories
    if content.get("survey"):
        result["survey_alignment"] = content["survey"]["alignment"]
        if result["survey_alignment"] == "separate_text":
            result["review_note"] = "综述已单独改写，新增引文需核实。用 save_literature_reading 同步最终结论和依据。"
    return result


register_tool(
    ToolDefinition(
        name="finalize_evidence_package",
        description=(
            "可选的文献证据包保存工具：把查询、纳入/排除论文、证据总结和未知项"
            "保存为 literature_evidence_package。没有找到论文时必须在 unknowns 中说明原因。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "artifact 名称"},
                "queries_json": {"type": ["array", "string"], "items": {}, "description": "查询条件 JSON 数组"},
                "included_papers_json": {"type": ["array", "string"], "items": {}, "description": "纳入论文 JSON 数组"},
                "excluded_papers_json": {"type": ["array", "string"], "items": {}, "default": "[]", "description": "排除论文及原因 JSON 数组"},
                "evidence_summary": {"type": "string", "description": "基于检索结果的简短证据结论；证据不足也要明确写出"},
                "reading_index_id": {"type": "string", "description": "核验后的阅读索引，引用其中与纳入论文相符的已定位引文和未知项。"},
                "unknowns_json": {"type": ["array", "string"], "items": {}, "default": "[]", "description": "未知项/未解决问题 JSON 数组"},
            },
            "required": ["name", "queries_json", "included_papers_json", "evidence_summary"],
        },
        allowed_node_types=["literature"],
        risk_level="low",
    ),
    _finalize_evidence_package,
)
