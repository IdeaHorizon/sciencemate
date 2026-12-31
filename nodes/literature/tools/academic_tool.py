"""E2E adapter: shared search, bounded model context, resumable candidate pages."""
from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

from core.kb_history import atomic_write
from core.tool_request import reserve_keys, reserved_keys
from shared.contrib.literature_identity import (ARXIV_DOI, PublicationIdentityIndex, arxiv_reference,
                                                content_key, paper_identity)
from shared.contrib.literature_provenance import selected_metadata_provenance

from . import academic_search
from .survey_writing import survey_guidance

PER_CALL = 30
SEEN_KEY = "_literature_model_paper_keys"
POOL_KEY = "_literature_academic_candidates"
SOURCE_FLAGS = {"arxiv": "include_arxiv", "biorxiv": "include_biorxiv", "medrxiv": "include_medrxiv",
                "semantic_scholar": "include_s2", "openalex": "include_openalex", "pubmed": "include_pubmed",
                "crossref": "include_crossref", "cnki": "include_cnki"}


def delivery_key(paper):
    """Charge the exact record delivered; identical titles alone can span years."""
    if key := content_key(paper):
        return "arxiv:" + key[len(ARXIV_DOI):] if key.startswith(ARXIV_DOI) else key
    if identity := paper_identity(paper):
        return f"{identity}|year:{paper.get('year') or ''}"
    return paper.get("candidate_ref") or ""


def _save(state, snapshot):
    if state is None:
        return
    if getattr(state, "root", None):
        path = Path(state.root) / "literature-candidates" / (snapshot["search_id"] + ".json")
        atomic_write(path, json.dumps(snapshot, ensure_ascii=False).encode())
    else:
        state.hook_state.setdefault(POOL_KEY, {})[snapshot["search_id"]] = snapshot


def _load(state, search_id):
    if state is None or not isinstance(search_id, str):
        return None
    # Only generated IDs may become path components. Earlier runs kept in-memory pools.
    if getattr(state, "root", None) and re.fullmatch(r"[a-f0-9]{32}", search_id):
        path = Path(state.root) / "literature-candidates" / (search_id + ".json")
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    return state.hook_state.get(POOL_KEY, {}).get(search_id)


def _coverage(diagnostics):
    strategy = diagnostics.get("strategy_diagnostics") or {}
    flags = []
    if (strategy.get("direct_query") or str(strategy.get("status", "")).startswith("fallback")
            or (strategy.get("query_provenance") or {}).get("translation_performed") is False):
        reason = strategy.get("planner_status") or strategy.get("planning_warning") or strategy.get("status") or "direct_query"
        request_status = strategy.get("translation_request_status")
        if request_status and request_status != reason:
            reason = f"{reason}, {request_status}"
        flags.append(f"使用原词检索，未扩展或翻译（{reason}）。未覆盖的方向需分别补查。")
    unavailable = diagnostics.get("unavailable_sources") or []
    if unavailable:
        flags.append("本轮来源未完成：" + ", ".join(unavailable))
    # A source may have returned hits on one query and failed on another.
    # Keep that distinction without copying provider response bodies into reports.
    warnings = [w for w in diagnostics.get("warnings") or [] if isinstance(w, dict)]
    failures = set()
    for warning in warnings:
        if warning.get("code") != "source_request_failed":
            continue
        status = warning.get("http_status")
        reason = "超时" if warning.get("reason") == "timeout" else "请求失败"
        if isinstance(status, int) and 400 <= status <= 599:
            reason = f"HTTP {status}"
        for source in warning.get("sources") or ():
            if isinstance(source, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,48}", source):
                failures.add(f"{source}（{reason}）")
    if failures:
        flags.append("部分请求未完成，涉及 " + "、".join(sorted(failures)))
    warning_codes = sorted({str(w["code"]) for w in warnings if w.get("code")})
    if warning_codes:
        flags.append("来源提示：" + ", ".join(warning_codes[:8]))
    sources = [k for k, v in (diagnostics.get("source_counts") or {}).items() if v]
    if len(sources) == 1:
        flags.append("候选仅来自 " + sources[0])
    return flags


def _page(state, snapshot: dict, *, offset: int | None = 0, limit: int = 20, detail=False, skip=None) -> dict:
    """Keep source ranks stable. Only implicit continuation skips prior deliveries."""
    candidates = snapshot["papers"]
    diagnostics = snapshot["diagnostics"]
    seen = reserved_keys(state, SEEN_KEY)
    delivered = set(state.hook_state.get(SEEN_KEY, ())) if state else set()
    cursor = max(0, offset or 0)
    projected, repeated = [], []
    count = 1 if detail else min(PER_CALL, max(1, limit))
    while cursor < len(candidates) and len(projected) < count:
        index = cursor
        cursor += 1
        item = dict(candidates[index])
        key = delivery_key(item)
        if not key:
            key = item["candidate_ref"] = f"{snapshot['search_id']}:{index}"
        # A fresh search can promote an earlier hit. Explicit ranks (including
        # detail reads) must never shift because another query delivered a paper.
        if skip is not None and index in skip:
            continue
        if skip is None and offset is None and not detail and key in seen:
            continue
        if key in delivered:
            repeated.append(index)
        seen.add(key)
        item["candidate_index"] = index
        item["quality_score"] = item.get("quality_score", item.get("score")) if item.get("score_breakdown") else None
        item["score_status"] = "scored" if item["quality_score"] is not None else "not_scored"
        projected.append(item)
    reserve_keys(state, SEEN_KEY, seen)
    def source_name(paper):
        label = paper.get("source") or "<empty>"
        if diagnostics.get("only_sources") and (paper.get("metadata_provenance") or {}).get("school_library") == label:
            return "school_library"
        return str(label).split("/", 1)[0].lower()

    counts = Counter(source_name(p) for p in projected)
    return {
        **diagnostics,
        **({"topic": snapshot["topic"]} if snapshot.get("topic") else {}),
        "status": "success", "search_id": snapshot["search_id"], "query": snapshot["query"],
        "offset": projected[0]["candidate_index"] if projected else cursor,
        "next_offset": cursor if cursor < len(candidates) else None, "candidate_count": len(candidates),
        "coverage": _coverage(diagnostics), "previously_delivered": repeated,
        "total": len(projected), "papers": projected, "detail": detail,
        "candidate_truncated_for_context": cursor < len(candidates),
        "returned_source_counts": dict(counts),
        "returned_sources": sorted(key for key in counts if key != "<empty>"),
    }


def _merge_candidate(previous, incoming, *, refresh=False):
    """Keep rank and source offsets stable, and translations tied to their own abstract."""
    merged = dict(previous)
    if refresh:
        merged.update(incoming)
    if doi := previous.get("doi") or incoming.get("doi"):
        merged["doi"] = doi
    for key in ("arxiv_id", "arxiv_url"):
        if incoming.get(key) and not merged.get(key):
            merged[key] = incoming[key]
    if (ref := arxiv_reference(incoming)).number:
        merged.setdefault("arxiv_id", ref.identifier)
        titles = [*(previous.get("title_aliases") or []), previous.get("title"), incoming.get("title")]
        alternatives = [t for t in dict.fromkeys(titles) if t and t != merged.get("title")]
        if alternatives:
            merged["title_aliases"] = alternatives
    before, after = previous.get("abstract") or "", incoming.get("abstract") or ""
    if before != after:
        old_size, new_size = len(before.strip()), len(after.strip())
        choose_new = new_size > old_size or (refresh and new_size == old_size)
        richer = incoming if choose_new else previous
        for key in ("abstract", "abstract_zh", "abstract_source", "abstract_provenance"):
            if key in richer:
                merged[key] = richer[key]
            else:
                merged.pop(key, None)
    merged["metadata_provenance"] = selected_metadata_provenance(previous, incoming, merged)
    return merged


def first_page(state, query, papers, diagnostics, limit, **extra):
    from .candidate_review import CandidateIdentities
    papers = list(papers)
    identities = CandidateIdentities(papers)
    unique = []
    positions = {}
    for paper in papers:
        if (ref := arxiv_reference(paper)).error:
            paper = dict(paper, identifier_error=ref.error, identifier_fields=list(ref.fields))
        key = identities.key(paper)
        if key is None or key not in positions:
            positions[key] = len(unique)
            unique.append(paper)
        else:
            pos = positions[key]
            unique[pos] = _merge_candidate(unique[pos], paper)
    diagnostics = dict(diagnostics)
    inputs = (getattr(state, "hook_state", {}) or {}).get("node_inputs") or {}
    if inputs.get("required_questions"):
        diagnostics["required_questions"] = inputs["required_questions"]
    if not diagnostics.get("source_counts"):
        diagnostics["source_counts"] = dict(Counter(p["source"] for p in unique if p.get("source")))
    snapshot = {"search_id": uuid.uuid4().hex, "query": query, "papers": unique,
                "diagnostics": diagnostics, **extra}
    _save(state, snapshot)
    return _page(state, snapshot, limit=limit)


async def search(state, query: str, max_results: int = 20, year_from: int | None = None, **options: Any) -> dict:
    """Question-mode default for the registered search_papers tool."""
    from .platform_sources import collect_sources
    switches = SOURCE_FLAGS
    allowed = options.get("only_sources")
    explicit = any(options.get(flag) is not None for flag in switches.values())
    legacy = {"arxiv", "semantic_scholar", "openalex", "crossref", "cnki"}
    sources = {name for name, flag in switches.items() if options.get(flag) is True or
               (options.get(flag) is None and (not explicit or name in legacy))}
    if allowed is not None:
        sources = set(switches).intersection(allowed)
        explicit = True
    if not sources:
        return {"status": "error", "error": "至少要启用一个检索来源", "code": "invalid_sources"}
    # Same default public sources as the search page; S2 remains available when
    # explicitly selected, without silently changing the UI's source policy.
    if not explicit:
        sources.discard("semantic_scholar")
    include_school = options.get("include_school") if options.get("include_school") is not None else not explicit
    if allowed is not None:
        include_school = "school_library" in allowed
    private_task = None
    screening = {}

    def progress(event):
        nonlocal private_task
        if event.get("stage") == "search_plan" and private_task is None and ("cnki" in sources or include_school):
            private_task = asyncio.create_task(collect_sources(
                query, event.get("search_plan", []), cnki="cnki" in sources,
                school=include_school,
            ))

    try:
        result = await academic_search.run_literature_search(
            {"query": query, "limit": 200}, progress,
            enabled_sources=sources if explicit else None, strict_sources=allowed is not None,
            year_from=year_from, screening=screening,
            full_abstracts=True,
        )
        extra = await private_task if private_task else {"papers": [], "warnings": [], "sources": {}}
    except asyncio.CancelledError:
        if private_task:
            private_task.cancel()
            await asyncio.gather(private_task, return_exceptions=True)
        raise
    except Exception as exc:
        if private_task:
            private_task.cancel()
            await asyncio.gather(private_task, return_exceptions=True)
        return {"status": "error", "code": getattr(exc, "code", "search_failed"), "error": str(exc)[:500]}
    # Platform-owned records stay in their user/institution stores. Never write
    # private CNKI/school records to the shared public literature index.
    from shared.contrib.literature_federation import merge_channels, merge_school_papers
    if allowed:
        from .search_engines import is_source_allowed
        result = dict(result, papers=[p for p in result.get("papers", []) if is_source_allowed(p.get("source"), sources)])
    school = extra.get("school_papers", []) if include_school else []
    cnki = extra.get("cnki_papers", []) if "cnki" in sources else []
    public_and_school = merge_school_papers(result, school, limit=200)
    papers = merge_channels(public_and_school["papers"], cnki)
    if year_from is not None:
        def within_year(paper):
            try:
                return int(str(paper.get("year"))[:4]) >= year_from
            except (TypeError, ValueError):
                return True
        papers = [p for p in papers if within_year(p)]
    diagnostics = {key: result.get(key) for key in (
        "search_plan", "decomposed_queries", "requested_sources", "attempted_sources", "unavailable_sources",
        "source_counts", "warnings", "timings", "strategy_diagnostics", "excluded_low_relevance",
    )}
    diagnostics["warnings"] = [*(diagnostics.get("warnings") or []), *extra["warnings"]]
    diagnostics["platform_sources"] = extra["sources"]
    diagnostics["requested_sources"] = sorted(sources | ({"school_library"} if include_school else set()))
    attempted = set(diagnostics.get("attempted_sources") or [])
    if extra["sources"].get("cnki", {}).get("jobs"):
        attempted.add("cnki")
    if extra["sources"].get("school", {}).get("state") == "completed":
        attempted.add("school_library")
    diagnostics["attempted_sources"] = sorted(attempted)
    unavailable = set(diagnostics.get("unavailable_sources") or [])
    for warning in extra["warnings"]:
        if warning.get("code", "").endswith("unavailable"):
            unavailable.update(warning.get("sources", []))
    diagnostics["unavailable_sources"] = sorted(unavailable)
    if allowed:
        diagnostics["only_sources"] = allowed
        diagnostics["unavailable_sources"] = sorted({"school_library" if s == "school" else s for s in unavailable})
    diagnostics["source_counts"] = {}
    for paper in papers:
        source = str(paper.get("source") or "")
        diagnostics["source_counts"][source] = diagnostics["source_counts"].get(source, 0) + 1
    diagnostics["public_candidate_count_before_admission"] = result.get("candidate_count")
    diagnostics["requested_query_mode"] = "question"
    diagnostics["query_result_cache_used"] = False
    if screening:
        admission = (result.get("strategy_diagnostics") or {}).get("admission") or {}
        reasons = Counter(admission.get("excluded_by_reason") or {})
        diagnostics["screening"] = {
            "scope": "public", "before": admission.get("candidate_count"),
            "eligible": admission.get("eligible_count"), "returned": admission.get("returned_count"),
            "rejected_by": dict(reasons.most_common(3)),
            "adjacent": sum(r["decision"] == "adjacent" for r in screening["records"]),
            "follow_up": "read_literature_screening(search_id, adjacent_only=true)",
        }
    page = first_page(state, query, papers, diagnostics, max(1, max_results),
                      public_and_school=public_and_school["papers"], year_from=year_from, screening=screening,
                      topic=options.get("topic"))
    if guidance := survey_guidance(state, options.get("topic")):
        page["survey_guidance"] = guidance
    return page


async def read_screening(state, search_id: str, offset: int = 0, limit: int = 10,
                         adjacent_only: bool = False, identity: str = "", **_) -> dict:
    """Independent audit cursor. Inspecting rejected hits must not mark them as delivered."""
    snapshot = _load(state, search_id)
    trace = snapshot and snapshot.get("screening")
    if not trace:
        return {"status": "error", "error": "当前运行没有该问题检索的筛选记录。"}
    records = trace["records"]
    if adjacent_only:
        records = sorted((r for r in records if r["decision"] == "adjacent"),
                         key=lambda row: row["relevance"], reverse=True)
    if identity:
        records = [r for r in records if r["identity"] == identity]
    offset = max(0, offset)
    batch = records[offset:offset + min(PER_CALL, max(1, limit))]
    end = offset + len(batch)
    return {"status": "success", "search_id": search_id, "offset": offset,
            "next_offset": end if end < len(records) else None, "record_count": len(records),
            **{key: snapshot["diagnostics"][key] for key in (
                "screening", "required_questions", "only_sources", "unavailable_sources"
            ) if key in snapshot["diagnostics"]},
            "adjacent_only": adjacent_only,
            "records": batch, "compiled_groups": trace["compiled_groups"],
            "planner_groups": trace["planner_groups"],
            "guidance": "相邻论文仅供补查，不能证明缺失的研究条件。可按题名用 search_papers 补查原文。"}


async def read_candidates(state, search_id: str, offset: int | None = None, limit: int = 20,
                          refresh_sources: bool = False, detail: bool = False, index_id: str = "", **_) -> dict:
    if index_id and search_id != "next":
        return {"status": "error", "error": "按阅读索引继续筛选时请使用 search_id=next。"}
    if search_id == "next":
        if offset is not None or refresh_sources or detail:
            return {"status": "error", "error": "指定序号、刷新来源或回读详情请提供原始 search_id。"}
        from .candidate_review import CandidatePool
        pool = CandidatePool(state)
        screening = None
        reservation = "literature_review:" + index_id
        if index_id:
            from .reading import _manifest
            try:
                if index_id not in {r["id"] for r in state.list_artifacts("literature_index", own_only=True)}:
                    raise ValueError("当前运行没有这份阅读索引。")
                screening = _manifest(state, index_id).get("screening", [])
            except (ValueError, TypeError) as exc:
                return {"status": "error", "error": str(exc)}
        snapshot, skip = pool.next_batch(reserved_keys(state, SEEN_KEY), screening=screening,
                                         planned=reserved_keys(None, reservation))
        if not snapshot:
            guidance = {"all_screened": "本次返回的候选均已有取舍记录，仍需留意来源覆盖范围。",
                        "reserved": "待处理条目已在同批请求中预留，请等本批结果返回。",
                        "empty": "本轮尚无候选，请检查来源覆盖和检索条件。"}
            return {"status": "success", "papers": [], "delivery_status": skip,
                    "guidance": guidance.get(skip, "没有新的题名可展示。已送达的论文仍须单独记录取舍理由。")}
        result = _page(state, snapshot, limit=limit, skip=skip)
        if index_id:
            # Sibling reservations live only within this model request. A later
            # request must see these rows again until a decision is recorded.
            sid = snapshot["search_id"]
            reserve_keys(None, reservation, {repr(pool.rows[sid, r["candidate_index"]]) for r in result["papers"]})
            result.setdefault("topic", snapshot["query"])
        return result
    snapshot = _load(state, search_id)
    if snapshot is None:
        return {"status": "error", "error": "当前运行没有这次检索的候选，请先调用 search_papers。"}
    if refresh_sources:
        from .platform_sources import call
        from shared.contrib.literature_federation import merge_channels
        diagnostics = snapshot["diagnostics"]
        jobs = diagnostics.get("platform_sources", {}).get("cnki", {}).get("jobs", [])
        if jobs:
            results = await asyncio.gather(*(call("cnki_status", {"job_id": job["id"]})
                                             for job in jobs), return_exceptions=True)
            if all(isinstance(job, dict) for job in results):
                cnki = merge_channels(*(job.get("result", {}).get("papers", []) for job in results))
                papers = merge_channels(snapshot["public_and_school"], cnki)
                year_from = snapshot.get("year_from")
                if year_from is not None:
                    def in_range(paper):
                        try:
                            return int(str(paper.get("year"))[:4]) >= year_from
                        except (TypeError, ValueError):
                            return True
                    papers = [p for p in papers if in_range(p)]
                # Keep issued candidate offsets stable when a slow source completes.
                existing = PublicationIdentityIndex()
                ordered = snapshot["papers"]
                previous_length = len(ordered)
                for old in ordered:
                    existing.remember(old)
                for paper in papers:
                    previous = existing.find(paper)
                    if previous is None:
                        ordered.append(paper)
                        existing.remember(paper)
                    else:
                        merged = _merge_candidate(previous, paper, refresh=True)
                        previous.clear()
                        previous.update(merged)
                        existing.remember(previous)
                if len(ordered) > previous_length and not detail:
                    # This explicit refresh returns the newly appended batch. Earlier
                    # offsets remain valid when the caller returns to its prior page.
                    offset = previous_length
                diagnostics["platform_sources"]["cnki"]["jobs"] = [
                    {k: job.get(k) for k in ("id", "query", "state", "count", "detail")} for job in results]
                if all(job.get("state") == "completed" for job in results):
                    diagnostics["warnings"] = [w for w in diagnostics.get("warnings", []) if w.get("code") != "cnki_pending"]
                diagnostics["source_counts"] = {}
                for paper in ordered:
                    source = str(paper.get("source") or "")
                    diagnostics["source_counts"][source] = diagnostics["source_counts"].get(source, 0) + 1
            else:
                diagnostics["warnings"] = [w for w in diagnostics.get("warnings", []) if w.get("code") != "cnki_refresh_failed"]
                diagnostics["warnings"].append({"code": "cnki_refresh_failed", "sources": ["cnki"],
                    "detail": "本次无法读取知网任务的新进度，已保留此前结果。"})
        _save(state, snapshot)
    return _page(state, snapshot, offset=offset, limit=limit, detail=detail)
