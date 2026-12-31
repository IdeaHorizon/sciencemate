"""search_papers —— 多源论文检索（Crossref + arXiv + bioRxiv + medRxiv + S2 + OpenAlex + PubMed + CNKI）
注册后 llm 可自主调。"""

from __future__ import annotations

import time
from typing import Any

from core.state import State
from core.tool_registry import RecordView, ToolDefinition, register_tool

from .academic_tool import PER_CALL, SEEN_KEY, SOURCE_FLAGS, delivery_key, first_page
from .filter import compute_quality_score, compute_relevance_score, quality_score_breakdown
from .search_engines import Paper, SearchManager, filter_papers_by_sources
from shared.contrib.literature_identity import record_identity

# The receipt owns local row numbers. candidate_index always points into the
# persistent search snapshot, even across skipped records and source refreshes.
_PAPER_VIEW = RecordView(
    field="papers", columns=("title", "year", "candidate_index"),
    metadata=("search_id", "candidate_count", "screening", "/strategy_diagnostics/translation_request_status",
              "/strategy_diagnostics/planner_status", "only_sources", "requested_sources", "attempted_sources",
              "returned_sources", "unavailable_sources", "coverage", "required_questions",
              "previously_delivered", "topic", "delivery_status", "review_update", "topic_budget", "survey_guidance"),
    seen_key=SEEN_KEY, identity=delivery_key,
)

_INDEX_REUSABLE_FIELDS = (
    "authors",
    "abstract",
    "year",
    "venue",
    "url",
    "pdf_url",
    "fields_of_study",
    "subjects",
    "pub_type",
    "pub_date",
    "keywords",
    "issn",
    "eissn",
    "nlm_id",
    "journal_abbr",
    "impact_factor",
)
_INDEX_CORE_FIELDS = ("title", "authors", "abstract", "year", "venue", "url")


def _reuse_local_indexes(
    mgr: SearchManager, papers: list[Paper]
) -> tuple[set[str], set[str], dict]:
    """只按本轮候选身份复用 Index；本地库绝不增加候选。"""
    started = time.monotonic()
    hit_keys: set[str] = set()
    complete_keys: set[str] = set()
    local_index = getattr(mgr, "local_index", None)
    if not local_index or not hasattr(local_index, "get_papers_by_identity"):
        return (
            hit_keys,
            complete_keys,
            {
                "available": False,
                "candidate_count": len(papers),
                "hit_count": 0,
                "complete_hit_count": 0,
                "incomplete_hit_count": 0,
                "elapsed_seconds": round(time.monotonic() - started, 4),
            },
        )

    try:
        cached_by_key = local_index.get_papers_by_identity(papers)
    except Exception as exc:
        return (
            hit_keys,
            complete_keys,
            {
                "available": False,
                "candidate_count": len(papers),
                "hit_count": 0,
                "complete_hit_count": 0,
                "incomplete_hit_count": 0,
                "error_type": type(exc).__name__,
                "elapsed_seconds": round(time.monotonic() - started, 4),
            },
        )

    for paper in papers:
        key = record_identity(paper)
        cached = cached_by_key.get(key)
        if not key or cached is None:
            continue
        hit_keys.add(key)
        for field in _INDEX_REUSABLE_FIELDS:
            current = getattr(paper, field, None)
            cached_value = getattr(cached, field, None)
            if not current and cached_value:
                setattr(paper, field, cached_value)
                paper.metadata_provenance[field] = (
                    cached.metadata_provenance.get(field) or "local_index"
                )
        if int(cached.citations or 0) > int(paper.citations or 0):
            paper.metadata_provenance["citations"] = (
                cached.metadata_provenance.get("citations") or "local_index"
            )
        paper.citations = max(
            int(getattr(paper, "citations", 0) or 0),
            int(getattr(cached, "citations", 0) or 0),
        )
        if all(getattr(paper, field, None) for field in _INDEX_CORE_FIELDS):
            complete_keys.add(key)

    return (
        hit_keys,
        complete_keys,
        {
            "available": True,
            "candidate_count": len(papers),
            "hit_count": len(hit_keys),
            "complete_hit_count": len(complete_keys),
            "incomplete_hit_count": len(hit_keys - complete_keys),
            "elapsed_seconds": round(time.monotonic() - started, 4),
        },
    )


def _year_int(value) -> int | None:
    try:
        return int(str(value)[:4])
    except (TypeError, ValueError):
        return None


async def _search_papers(
    state: State,
    query: str,
    max_results: int = 20,
    year_from: int | None = None,
    include_arxiv: bool | None = None,
    include_biorxiv: bool | None = None,
    include_medrxiv: bool | None = None,
    include_s2: bool | None = None,
    include_openalex: bool | None = None,
    include_pubmed: bool | None = None,
    include_crossref: bool | None = None,
    include_cnki: bool | None = None,
    crossref_query_mode: str = "full",
    topic: str | None = None,
    only_sources: list[str] | None = None,
    **_: Any,
) -> dict:
    """从多源检索论文（arXiv + bioRxiv + medRxiv + S2 + OpenAlex + PubMed + Crossref + CNKI）。
    
    Use when: 新课题探索、多源对比。
    Do NOT use when: 只需单一来源（用对应专用工具）。
    """
    # query 非空由 parameters_schema 的 minLength=1 声明，派发口核取值。
    max_results = min(max(1, max_results), 100)

    source_switches = {
        "arxiv": include_arxiv,
        "biorxiv": include_biorxiv,
        "medrxiv": include_medrxiv,
        "semantic_scholar": include_s2,
        "openalex": include_openalex,
        "pubmed": include_pubmed,
        "crossref": include_crossref,
        "cnki": include_cnki,
    }
    if only_sources is not None:
        enabled_sources = set(source_switches).intersection(only_sources)
    elif any(value is not None for value in source_switches.values()):
        # 兼容新增来源之前的调用：原有来源的省略项沿用历史默认开启；调用方
        # 不可能声明当时尚不存在的新来源，因此新增来源省略时不自动混入。
        legacy_sources = {"arxiv", "semantic_scholar", "openalex", "crossref", "cnki"}
        enabled_sources = {
            source
            for source, enabled in source_switches.items()
            if enabled is True or (enabled is None and source in legacy_sources)
        }
    else:
        # 无来源参数时，所有来源在同一层级并默认开启。
        enabled_sources = set(source_switches)

    # 所有 include_* 都关 → 参数错误，明确报错而不是"悄悄按默认全开"。
    # （issue #230：底层曾把空白名单当 falsy 回退成全部来源，"全关" 反而等于 "全开"）
    if not enabled_sources:
        return {"status": "error",
                "error": "至少要启用一个来源（include_arxiv / include_biorxiv / "
                         "include_medrxiv / include_s2 / include_openalex / "
                         "include_pubmed / include_crossref / include_cnki）"}

    try:
        # Mixed-provider DOI metadata is outside an explicit source restriction.
        mgr = SearchManager(use_local_index=False) if only_sources else SearchManager()
        # targeted_lookup 自动启用主题 + Crossref 题名双通道；调用方显式传 title
        # 时仍只走题名通道，普通搜索和 E2E 默认保持 full。
        effective_crossref_mode = crossref_query_mode
        if (effective_crossref_mode == "full" and state is not None
                and state.hook_state.get("_request_mode") == "targeted_lookup"):
            effective_crossref_mode = "dual"
        pipeline_started = time.monotonic()
        retrieval_started = time.monotonic()
        papers = await mgr.search_all(
            query,
            max_per_source=max_results,
            enabled_sources=enabled_sources,
            # 本轮远程检索决定候选；本地库只能按身份补字段，不能添加候选。
            include_local_catalog=False,
            use_query_cache=False,
            # 先召回、去重和预排，再补齐高价值候选。
            enrich_metadata=False,
            persist_results=False,
            **({"crossref_query_mode": effective_crossref_mode}
               if effective_crossref_mode != "full" else {}),
        )
        retrieval_seconds = round(time.monotonic() - retrieval_started, 4)
        # 审计信息要在排序/切片**之前**取：切片会退化成普通 list，属性就丢了
        audit = papers.audit_dict() if hasattr(papers, "audit_dict") else {}
        if only_sources:
            papers, _ = filter_papers_by_sources(papers, enabled_sources)
        if year_from is not None:
            papers = [p for p in papers if not p.year or _year_int(p.year) is None
                      or _year_int(p.year) >= int(year_from)]

        _, complete_hit_keys, index_reuse = _reuse_local_indexes(mgr, papers)

        def score_and_sort(items: list[Paper]) -> None:
            for paper in items:
                relevance = compute_relevance_score(paper, query)
                paper.score = compute_quality_score(paper, relevance=relevance)
                # 仅 targeted dual/title 召回：题名通道命中是精确补查证据，
                # 给小幅稳定加权，防止被同一事件的宽泛主题结果挤掉。
                if (paper.metadata_provenance or {}).get("crossref_query_mode") == "title":
                    paper.score = min(1.0, paper.score + 0.035)
                paper.relevance_score = relevance
            items.sort(key=lambda paper: paper.score, reverse=True)

        # 预筛只排除靠后的 25%，降低补齐开销，同时保护“标题弱相关但摘要
        # 强相关”的论文。补齐后对全体候选重新评分。
        score_and_sort(papers)
        preliminary_keep_n = max(50, (len(papers) * 3 + 3) // 4)
        preliminary = papers[:min(preliminary_keep_n, len(papers))]

        attempted_enrichment_keys: set[str] = set()
        if state is not None:
            attempted_enrichment_keys = set(
                state.hook_state.get("_literature_enrichment_attempted_keys", [])
            )
        enrichment_targets = []
        for paper in preliminary:
            key = record_identity(paper)
            if (not key or key in complete_hit_keys
                    or key in attempted_enrichment_keys or not paper.doi):
                continue
            if any(not getattr(paper, field, None)
                   for field in _INDEX_CORE_FIELDS[1:]):
                enrichment_targets.append(paper)
                attempted_enrichment_keys.add(key)

        enrichment_started = time.monotonic()
        if enrichment_targets:
            await mgr._enrich_metadata_cross_source(
                enrichment_targets, set(enabled_sources)
            )
        enrichment_seconds = round(time.monotonic() - enrichment_started, 4)
        if state is not None:
            state.hook_state["_literature_enrichment_attempted_keys"] = sorted(
                attempted_enrichment_keys
            )

        score_and_sort(papers)

        # 全部远程候选统一写一次 Index；入库不会改变当前候选和排序。
        local_index = getattr(mgr, "local_index", None)
        index_persistence = {
            "attempted": bool(local_index and papers),
            "status": "skipped",
            "added_or_updated": 0,
            "skipped": 0,
        }
        if local_index and papers:
            try:
                added, skipped = local_index.add_papers(papers, query)
                index_persistence.update({
                    "status": "success",
                    "added_or_updated": int(added),
                    "skipped": int(skipped),
                })
            except Exception as exc:
                index_persistence.update({
                    "status": "error", "error_type": type(exc).__name__,
                })

        # 每次检索保留候选的 50%；若不足 50 篇则保留全部（等价于
        # “50% 后不到 50 篇就留下前 50 篇”，但不凭空制造结果）。
        keep_n = max(50, (len(papers) + 1) // 2)
        candidate_papers = papers[:min(keep_n, len(papers))]
        complete_preliminary_hits = sum(
            record_identity(paper) in complete_hit_keys for paper in preliminary
        )
        pipeline_timings = {
            "retrieval_seconds": retrieval_seconds,
            "index_reuse_seconds": index_reuse["elapsed_seconds"],
            "metadata_enrichment_seconds": enrichment_seconds,
            "total_seconds": round(time.monotonic() - pipeline_started, 4),
        }
        result = []
        for p in candidate_papers:
            result.append({
                "title": p.title or "",
                "authors": ", ".join(p.authors) if p.authors else "",
                "year": p.year or "",
                "doi": p.doi or "",
                **({"arxiv_id": p.arxiv_id} if getattr(p, "arxiv_id", "") else {}),
                "url": p.url or "",
                "venue": p.venue or "",
                "source": getattr(p, 'source', '') or "",
                "abstract": p.abstract or "", "pdf_url": p.pdf_url or "",
                "citations": p.citations or 0,
                "quality_score": round(p.score, 4),
                "score_breakdown": quality_score_breakdown(p, getattr(p, "relevance_score", 0.0)),
                "index_completeness": {
                    field: bool(getattr(p, field, ""))
                    for field in ("title", "authors", "year", "doi", "url", "abstract", "venue", "source")
                },
                "metadata_provenance": dict(getattr(p, "metadata_provenance", {}) or {}),
            })

        diagnostics = {
            "requested_query_mode": effective_crossref_mode,
            "requested_sources": audit.get("requested_sources", sorted(enabled_sources)),
            "attempted_sources": audit.get("attempted_sources", []),
            "unavailable_sources": audit.get("unavailable_sources", []),
            "raw_source_counts": audit.get("raw_source_counts", {}),
            "deduped_source_counts": audit.get("deduped_source_counts", {}),
            "source_diagnostics": audit.get("source_diagnostics", {}),
            "from_cache": audit.get("from_cache", False),
            "warnings": audit.get("warnings", []),
            "index_reuse": index_reuse,
            "index_persistence": index_persistence,
            "metadata_enrichment": {
                "policy": "post_dedup_high_value_candidates_only",
                "target_count": len(enrichment_targets),
                "skipped_complete_cache_hits": complete_preliminary_hits,
                "run_level_repeat_suppression": state is not None,
                "elapsed_seconds": enrichment_seconds,
            },
            "pipeline_timings": pipeline_timings,
            "query_result_cache_used": False,
            "local_catalog_added_candidates": False,
        }

        if only_sources:
            diagnostics.update(only_sources=only_sources, requested_sources=only_sources)
            if "school_library" in only_sources:
                result = await _with_school(query, year_from, result, diagnostics)
        return first_page(state, query, result, diagnostics, min(max_results, PER_CALL), topic=topic)

    except Exception as e:
        return {"status": "error", "error": f"搜索失败: {type(e).__name__}: {str(e)[:200]}"}


def _recover_interrupted_search(arguments: dict, *, state: State, tool_call_id: str):
    # Question-mode CNKI can create a browser job. Its physical owner must
    # reconcile that job. An explicitly public lookup has no such submission.
    if arguments.get("include_cnki") is not False or arguments.get("include_school") is True:
        return None
    # The conversation store already restored any confirmed, call-bound result.
    # Index rows may predate the request or reflect a partially completed lookup.
    return {"result": {
        "status": "error", "code": "search_result_unavailable_after_interruption",
        "query": arguments.get("query"), "tool_call_id": tool_call_id,
        "automatic_retry_performed": False,
        "error": "The public lookup was interrupted before its result was confirmed. "
                 "It supplies no citation evidence or evidence of zero matches. "
                 "Continue with verified sources or make a new lookup if needed.",
    }}


def _topic_budget(state, topic, limit):
    """Count this run's completed retrievals, never reads or automatic query variants."""
    if state is None or not topic or not hasattr(state, "hook_state"):
        return
    key = " ".join(topic.casefold().split())
    limits = state.hook_state.get("literature_topic_limits", {})
    if limit is not None:
        limits[key] = min(limits.get(key, limit), limit)
        state.hook_state["literature_topic_limits"] = limits
    if key not in limits:
        return
    from .candidate_review import snapshots
    ids = [s["search_id"] for s in snapshots(state)
           if " ".join((s.get("topic") or "").casefold().split()) == key]
    return dict(limit=limits[key], search_ids=ids, remaining=max(0, limits[key] - len(ids)))


async def _with_school(query, year_from, papers, diagnostics):
    """Merge private hits after public index persistence, using the current user's permissions."""
    from .platform_sources import collect_sources
    from shared.contrib.literature_federation import merge_school_papers
    extra = await collect_sources(query, [], cnki=False, school=True)
    diagnostics["platform_sources"] = extra["sources"]
    diagnostics.setdefault("warnings", []).extend(extra["warnings"])
    if extra["sources"].get("school", {}).get("state") == "completed":
        diagnostics["attempted_sources"].append("school_library")
    else:
        diagnostics["unavailable_sources"].append("school_library")
    private = [p for p in extra.get("school_papers", [])
               if year_from is None or (_year_int(p.get("year")) or year_from) >= year_from]
    return merge_school_papers({"papers": papers}, private, limit=200)["papers"]


async def _dispatch_search_papers(state, query: str, query_mode: str = "question",
                                  topic_search_limit: int | None = None, only_sources=None, **kwargs):
    inputs = (getattr(state, "hook_state", {}) or {}).get("node_inputs") or {}
    assignment_sources = inputs.get("only_sources")
    if only_sources is not None or assignment_sources is not None:
        flags = {**SOURCE_FLAGS, "school_library": "include_school"}
        for selection in (assignment_sources, only_sources):
            if selection is not None and (not isinstance(selection, list) or not selection
                    or any(not isinstance(s, str) or s not in flags for s in selection)):
                return {"status": "error", "code": "invalid_sources", "error": "请明确指定允许检索的来源。"}
        only_sources = sorted(set(only_sources or assignment_sources))
        if assignment_sources and not set(only_sources).issubset(assignment_sources):
            return {"status": "error", "code": "invalid_sources", "error": "补查不能扩大本次任务的 only_sources。"}
        for source, flag in flags.items():
            if kwargs.get(flag) is not None and kwargs[flag] != (source in only_sources):
                return {"status": "error", "code": "invalid_sources", "error": f"only_sources 与 {flag} 冲突。"}
            kwargs[flag] = source in only_sources
        kwargs["only_sources"] = only_sources
    topic = kwargs.get("topic")
    if topic_search_limit is not None and (not topic or not topic.strip()
                                           or type(topic_search_limit) is not int or topic_search_limit < 1):
        return {"status": "error", "error": "topic_search_limit requires a topic and a positive integer"}
    budget = _topic_budget(state, topic, topic_search_limit)
    if budget and not budget["remaining"]:
        return {"status": "success", "delivery_status": "topic_search_limit", "papers": [],
                "topic": topic, "topic_budget": budget,
                "guidance": "已达到本专题指定的检索次数。没有发送新请求，请回读已有检索，继续逐篇筛选。"}
    # Existing programmatic keyword callers retain their explicit contract. The
    # agent-facing default now uses the same question pipeline as the search UI.
    if only_sources == ["school_library"] and query_mode in ("question", "keywords"):
        diagnostics = dict(only_sources=only_sources, requested_sources=only_sources, attempted_sources=[],
                           unavailable_sources=[], requested_query_mode=query_mode)
        papers = await _with_school(query, kwargs.get("year_from"), [], diagnostics)
        result = first_page(state, query, papers, diagnostics, kwargs.get("max_results", 20), topic=topic)
    elif query_mode == "keywords" or kwargs.get("crossref_query_mode") == "title":
        result = await _search_papers(state, query, **kwargs)
    elif query_mode == "question":
        from .academic_tool import search
        result = await search(state, query, **kwargs)
    else:
        return {"status": "error", "error": "query_mode 必须为 question 或 keywords"}
    if budget:
        result["topic_budget"] = _topic_budget(state, topic, None)
    if result.get("search_id") and result.get("candidate_count"):
        from .reading import extend_survey
        if update := await extend_survey(state):
            result["review_update"] = update
    return result


register_tool(
    ToolDefinition(
        name="search_papers",
        result_view=_PAPER_VIEW,
        uses_request_model=True,
        description=(
            "从多源（arXiv + bioRxiv + medRxiv + S2 + OpenAlex + PubMed + Crossref + CNKI）检索学术论文，"
            "自动去重、按综合质量分排序；候选由本轮远程结果决定，本地 Index "
            "只按 DOI/标题复用字段，不会把历史论文塞进当前结果。元数据补齐只作用于"
            "预筛后的高价值候选。\n\n"
            "**Use when**：\n"
            "  - 探索新课题，想看多源结果\n"
            "  - 需要完整元数据（标题/作者/DOI/摘要/期刊）\n\n"
            "只有用户明确限制检索来源时才设置 only_sources，后续补查保持同一限制。"
            "排版、体裁和来源偏好不限制检索。保留用户提出的各个问题，分别说明证据与缺口。\n\n"
            "**语言**：默认 question 模式直接传原始自然语言问题，与学术搜索共用"
            "中英文规划、同义词、AND/OR、相关性准入、排序和索引缓存。平台运行时"
            "复用当前用户的知网浏览器任务与学校库权限。不要预先翻译或反复拆词。"
            "仅已确定的题名补查/严格来源关键词使用 query_mode=keywords。\n\n"
            "**关键参数**：\n"
            "  - query: 原始问题或针对证据缺口的自然语言问题\n"
            "  - query_mode: question（默认共享学术检索）或 keywords（精确补查兼容入口）\n"
            "  - max_results: 默认展示 20 篇；question 模式每次最多展示 30 篇，完整候选保留供分页\n"
            "  - crossref_query_mode: full（默认主题检索）或 title（定向补查时按题名/事件词检索 Crossref）\n"
            "  - include_*: 控制各来源开关（关掉的源**不会**出现在结果里；"
            "全部关掉是参数错误，不会回退成全开）\n\n"
            "**返回**：papers 或 record_page 标题索引。用 read_tool_result(field=/papers/序号) 查详情，用 next_record_offset 续读本回执，再用 search_id 和 source_next_offset（原始结果为 next_offset）调用 read_literature_candidates。candidate_index 是检索内序号，previously_delivered 列出已交付过的候选序号。coverage 提示降级与覆盖缺口；学校库/知网保留自身顺序，不虚构质量分。\n"
            "  - requested_sources / attempted_sources / unavailable_sources / returned_sources\n"
            "  - strategy_diagnostics / timings：准入、复用、补齐和阶段耗时（keywords 模式保留原诊断字段）\n"
            "  - query_result_cache_used 固定为 false：查询结果不缓存，只复用论文 Index\n"
            "  - warnings: 机器可读告警（如知网等待验证/任务未完成/私有来源不可用）\n"
            "  被关掉的源一篇都不会返回；要的源不可用时是零结果 + warning，"
            "看到 total=0 先读 unavailable_sources / warnings 再决定换词还是换源。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "description": "原始自然语言问题；仅 keywords 模式要求调用方提供检索词。",
                },
                "query_mode": {"type": "string", "enum": ["question", "keywords"], "default": "question"},
                "topic": {"type": "string", "description": "问题所属专题。同一专题的不同检索式沿用相同名称。"},
                "topic_search_limit": {"type": "integer", "minimum": 1, "description":
                    "仅当用户明确限制每个专题的检索次数时，在各专题首次检索时填写。回读已有结果不占次数。"},
                "include_school": {"type": "boolean", "description": "含当前用户学校库；仅 question 模式可用。"},
                "max_results": {
                    "type": "integer",
                    "default": 20,
                    "minimum": 1,
                    "maximum": 100,
                },
                "crossref_query_mode": {
                    "type": "string",
                    "enum": ["full", "title"],
                    "default": "full",
                    "description": "仅定向补查使用 title；普通检索保持 full。",
                },
                "year_from": {
                    "type": "integer",
                    "description": "可选：只取这一年及以后发表的；年份缺失的条目保留。",
                },
                "only_sources": {
                    "type": "array", "minItems": 1,
                    "items": {"type": "string", "enum": [*SOURCE_FLAGS, "school_library"]},
                    "description": "明确限定候选来源，如只检索 arXiv 时填 [\"arxiv\"]。来源不可用时保留缺口。",
                },
                "include_arxiv": {"type": "boolean", "description": "含 arXiv"},
                "include_biorxiv": {
                    "type": "boolean",
                    "description": "含 bioRxiv 预印本",
                },
                "include_medrxiv": {
                    "type": "boolean",
                    "description": "含 medRxiv 预印本",
                },
                "include_s2": {
                    "type": "boolean",
                    "description": "含 Semantic Scholar",
                },
                "include_openalex": {
                    "type": "boolean",
                    "description": "含 OpenAlex",
                },
                "include_pubmed": {
                    "type": "boolean",
                    "description": "含 PubMed 生物医学文献",
                },
                "include_crossref": {
                    "type": "boolean",
                    "description": "含 Crossref",
                },
                "include_cnki": {"type": "boolean", "description": "含 CNKI 知网"},
            },
            "required": ["query"],
        },
        allowed_node_types=["literature"],
        risk_level="low",
        required_runtime_capability="external_retrieval",
        interrupted_recovery=_recover_interrupted_search,
    ),
    _dispatch_search_papers,
)


async def _read_literature_candidates(state, **kwargs):
    from .academic_tool import read_candidates
    return await read_candidates(state, **kwargs)


register_tool(ToolDefinition(
    name="read_literature_candidates",
    result_view=_PAPER_VIEW,
    description=(
        "search_id=next 从各专题中已展示篇数最少的专题取下一批未展示题名，不重发网络查询。"
        "同时传 index_id 时按阅读索引续筛，优先取筛选较少的专题，包含已展示但未记录判断的论文。"
        "从本次运行的 search_id 续读，不重发检索。传 offset=source_next_offset（原始结果为 next_offset）"
        "按原排名读取。省略 offset 自动跳过已交付或同批预留的论文。指定 offset=candidate_index 和 "
        "detail=true 回读该篇完整题录。长记录用 read_tool_result 读取 /papers/0。"
        "refresh_sources=true 查询原知网任务，追加新候选并保留原序号。"
    ),
    parameters_schema={"type": "object", "properties": {
        "search_id": {"type": "string", "minLength": 1},
        "index_id": {"type": "string", "description": "仅在 search_id=next 时选填，使用本次运行的阅读索引。"},
        "offset": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 20},
        "refresh_sources": {"type": "boolean", "default": False},
        "detail": {"type": "boolean", "default": False},
    }, "required": ["search_id"]},
    allowed_node_types=["literature"], risk_level="low",
), _read_literature_candidates)


async def _read_literature_screening(state, **kwargs):
    from .academic_tool import read_screening
    return await read_screening(state, **kwargs)


register_tool(ToolDefinition(
    name="read_literature_screening",
    result_view=RecordView(field="records", columns=("title", "decision", "reason", "matched", "missing"),
                           metadata=("search_id", "record_count", "screening", "required_questions",
                                     "only_sources", "unavailable_sources", "adjacent_only", "guidance")),
    description=(
        "按 question 模式的 search_id 回查本次公开来源的逐篇筛选依据。传 adjacent_only=true 查相邻工作，"
        "仅供补查；用 identity 精确查 DOI 或 title:规范化题名。按 next_offset 或 source_next_offset 翻页。"
        "回执过长时用 read_tool_result 读取 /records/0、compiled_groups（实际条件）和 planner_groups（原分组）。"
    ),
    parameters_schema={"type": "object", "properties": {
        "search_id": {"type": "string", "minLength": 1},
        "offset": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 30},
        "adjacent_only": {"type": "boolean", "default": False},
        "identity": {"type": "string"},
    }, "required": ["search_id"]},
    allowed_node_types=["literature"], risk_level="low",
), _read_literature_screening)
