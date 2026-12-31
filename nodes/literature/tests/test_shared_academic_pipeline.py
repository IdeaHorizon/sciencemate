"""UI/E2E parity at the real retrieval pipeline, with deterministic providers."""
import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

import platform_runtime as runtime
from nodes.literature.tools import academic_search, academic_strategy, local_index, search_engines
from nodes.literature.tools import academic_tool, platform_sources
from nodes.literature.tools.search_papers import _dispatch_search_papers
from nodes.literature.tools.search_engines import Paper, SearchManager, SearchResults


@pytest.fixture
def providers(monkeypatch, tmp_path):
    monkeypatch.setenv("HARNESS_LITERATURE_HOME", str(tmp_path))
    monkeypatch.delenv("HARNESS_LITERATURE_ACCESS_FILE", raising=False)
    index = local_index.LocalPaperIndex(tmp_path / "index.sqlite3")
    monkeypatch.setattr(local_index, "get_index", lambda: index)
    queries, enrichment, crossref_calls = [], [], []
    rows = [Paper(title=f"Particle sedimentation in viscous fluids {i}",
                  doi=f"10.1/particle-{i}", source="arxiv", year=2025,
                  authors=["Test Author"], venue="Research", url=f"https://example.invalid/{i}",
                  abstract="Particle sedimentation in viscous fluids was studied experimentally.")
            for i in range(45)]
    rows += [deepcopy(rows[0]), Paper(title="Editorial Board", doi="10.1/editorial", source="arxiv"),
             Paper(title="Optical encryption in perovskites", doi="10.1/unrelated", source="arxiv")]

    class Manager:
        local_index = index
        def __init__(self, **kwargs): pass
        async def search_all(self, query, **kwargs):
            queries.append((query, kwargs))
            assert not kwargs["use_query_cache"] and not kwargs["include_local_catalog"]
            assert not kwargs["persist_results"] and not kwargs["enrich_metadata"]
            return SearchResults(deepcopy(rows), requested_sources=kwargs["enabled_sources"], attempted_sources=["arxiv"])
        def _merge_results(self, left, right):
            return list({p.doi: p for p in [*left, *right]}.values())
        async def _enrich_metadata_cross_source(self, papers, sources):
            enrichment.extend(p.doi for p in papers)

    class Crossref:
        def __init__(self, client): pass
        async def search_title(self, query, **kwargs):
            crossref_calls.append("title")
            return []
        async def search(self, query, **kwargs):
            crossref_calls.append("journal")
            return []

    plan = {"english_query": "particle sedimentation", "concept_groups": [["particle sedimentation"]],
            "bilingual_queries": [{"label": "主题", "en": "particle sedimentation", "zh": "颗粒沉降"}]}
    monkeypatch.setattr(academic_strategy, "generate_academic_strategy", lambda q: (deepcopy(plan), {}))
    monkeypatch.setattr(search_engines, "SearchManager", Manager)
    monkeypatch.setattr(search_engines, "CrossrefSearch", Crossref)
    return SimpleNamespace(index=index, queries=queries, enrichment=enrichment, crossref=crossref_calls, rows=rows)


@pytest.mark.parametrize("question,requirements,missing", [
    ("combining pruning and machine unlearning in language models order of operations",
     [("language models", "语言模型"), ("order of operations", "顺序")], ["g4"]),
    ("pruning meets unlearning model compression forgetting",
     [("model compression", "模型压缩"), ("forgetting", "遗忘")], ["g3", "g4"]),
    ("combining machine unlearning with pruning or quantization of large language models",
     [("quantization", "量化"), ("large language models", "大语言模型")], []),
])
@pytest.mark.asyncio
async def test_public_screening_survives_empty_page_and_restart(providers, monkeypatch, tmp_path,
                                                               question, requirements, missing):
    from nodes.literature.tools import bilingual_strategy, strategy_generator
    from core.paths import literature_cache_dir

    def planner(system, user, *, diagnostics, **kwargs):
        diagnostics["status"] = "ok"
        return json.dumps({"core_concepts": [
            {"en": [en], "zh": [zh], "role": "method", "background_optional": False}
            for en, zh in [("unlearning", "遗忘"), ("pruning", "剪枝"), *requirements]],
            "search_groups": [{}]})

    monkeypatch.setattr(strategy_generator, "_call_llm", planner)
    monkeypatch.setattr(academic_strategy, "generate_academic_strategy", bilingual_strategy.generate)
    providers.rows[:] = [
        Paper(title="LLM-Eraser: Optimizing Large Language Model Unlearning through Selective Pruning",
              doi="10.1145/3690624.3709312", source="crossref", abstract="A selective pruning method."),
        Paper(title="Cosmic distances", doi="10.1145/unrelated", source="crossref")]
    state = SimpleNamespace(root=tmp_path, hook_state={})
    result = await _dispatch_search_papers(state, question, include_arxiv=True, include_cnki=False)
    assert result["status"] == "success"
    assert result["candidate_count"] == (0 if missing else 1)
    assert result["screening"]["before"] == 2
    assert result["screening"]["eligible"] == result["candidate_count"]
    assert result["screening"]["adjacent"] == int(bool(missing))
    audit_id = result["strategy_diagnostics"]["audit_id"]
    audit = json.loads((literature_cache_dir() / "search_audits" / (audit_id + ".json")).read_text())
    trace = audit["screening"]
    assert len(trace["planner_groups"]["core"]) == 4
    assert len(trace["compiled_groups"]) == (4 if missing else 3)
    assert "records" not in result["strategy_diagnostics"]
    restarted = SimpleNamespace(root=tmp_path, hook_state={})
    page = await academic_tool.read_screening(restarted, result["search_id"], limit=1)
    row = page["records"][0]
    assert row["identity"] == "10.1145/3690624.3709312"
    assert row["matched"] == [g for g in trace["compiled_groups"] if g not in missing]
    assert row["missing"] == missing
    assert row["reason"] == ("facets" if missing else "direct")
    assert row["relevance"] >= .4
    assert row["identity"] == trace["records"][0]["identity"]
    assert page["next_offset"] == 1
    tail = await academic_tool.read_screening(restarted, result["search_id"], offset=1)
    assert tail["records"][0]["identity"] == "10.1145/unrelated" and tail["next_offset"] is None
    neighbours = await academic_tool.read_screening(restarted, result["search_id"], adjacent_only=True)
    assert [n["identity"] for n in neighbours["records"]] == ([row["identity"]] if missing else [])
    assert not restarted.hook_state.get(academic_tool.SEEN_KEY)


@pytest.mark.asyncio
async def test_model_sees_empty_result_reason_and_can_follow_adjacent_titles(providers, monkeypatch, tmp_path):
    from core.agent_loop import run_loop
    from core.harness import NodeHarness
    from core.llm import LLMResponse
    from core.state import State

    question = "river particle sedimentation in viscous fluids"
    plan = {"english_query": question, "concept_groups": [["river"], ["particle"], ["sedimentation"]],
            "bilingual_queries": [{"label": "topic", "en": question, "zh": "河流颗粒沉降"}]}
    monkeypatch.setattr(academic_strategy, "generate_academic_strategy", lambda q: (deepcopy(plan), {}))
    state = State.new("literature", tmp_path / "runs")
    names = ["search_papers", "read_literature_screening"]

    class Reader:
        async def chat(self, messages, **_):
            results = [m for m in messages if m.role == "tool"]
            if not results:
                args = {"query": question, "include_cnki": False}
            else:
                receipt = json.loads(results[-1].content)
                assert len(results[-1].content.encode()) <= 4096
                receipt_counts = receipt["screening"]
                assert receipt_counts["before"] == 47 and receipt_counts["eligible"] == 0
                assert receipt_counts["rejected_by"]["facets"] == receipt_counts["adjacent"] == 45
                assert names[1] in receipt_counts["follow_up"]
                if results[-1].name == names[1]:
                    page = receipt["record_page"]
                    assert page["rows"][0][1:] == [providers.rows[0].title, "adjacent", "facets",
                                                   ["g2", "g3"], ["g1"]]
                    assert receipt["source_next_offset"] == 30
                    return LLMResponse(content="done", tool_calls=[], finish_reason="stop", usage={})
                assert receipt["candidate_count"] == 0
                args = {"search_id": receipt["search_id"], "adjacent_only": True, "limit": 30}
            call = {"id": str(len(results)), "type": "function",
                    "function": {"name": names[len(results)], "arguments": json.dumps(args)}}
            return LLMResponse(content="", tool_calls=[call], finish_reason="tool_calls", usage={})

    # Exercise structured pagination on a deployment with a 4 KiB page,
    # independent of the default context window.
    harness = NodeHarness(node_type="literature", max_context_tokens=16000,
                          max_output_tokens=2048, max_turns=4, tools=names)
    run = await run_loop(harness, state, [], Reader())
    assert run.status == "completed"
    assert not state.hook_state.get(academic_tool.SEEN_KEY)


@pytest.mark.asyncio
async def test_ui_and_e2e_share_admission_order_and_cache(providers):
    ui = await runtime.run_literature_search({"query": "颗粒沉降"})
    state = SimpleNamespace(hook_state={})
    e2e = await _dispatch_search_papers(state, "颗粒沉降", max_results=30)
    assert e2e["status"] == "success"
    assert len(ui["papers"]) == e2e["candidate_count"] == 45
    assert all(p["doi"] not in {"10.1/editorial", "10.1/unrelated"} for p in ui["papers"])
    assert [p["doi"] for p in e2e["papers"]] == [p["doi"] for p in ui["papers"][:30]]
    assert [p["quality_score"] for p in e2e["papers"]] == [p["score"] for p in ui["papers"][:30]]
    assert e2e["strategy_diagnostics"]["metadata_reuse"]["cached_count"] == 47
    calls = len(providers.queries)
    page = await academic_tool.read_candidates(state, e2e["search_id"], e2e["next_offset"], 30)
    assert len(providers.queries) == calls
    assert [p["doi"] for p in page["papers"]] == [p["doi"] for p in ui["papers"][30:]]
    assert page["next_offset"] is None
    assert any(w["code"] == "platform_sources_unavailable" for w in e2e["warnings"])


@pytest.mark.asyncio
async def test_query_round_keeps_every_original_keyword_group_without_seven_category_passes(providers,monkeypatch):
    from nodes.literature.tools import academic_paging
    original=['particle sedimentation','particle sedimentation AND (fluid OR liquid)']
    plan={"english_query":original[0],"concept_groups":[["particle sedimentation"]],
          "bilingual_queries":[{"label":str(i),"en":q,"zh":"颗粒沉降"+str(i)} for i,q in enumerate(original)]}
    monkeypatch.setattr(academic_strategy,'generate_academic_strategy',lambda q:(deepcopy(plan),{}))
    seen=[]
    async def collect(manager,query,sources,limits,position,**kwargs):
        seen.append((query,kwargs.get('category'),position))
        return SearchResults(deepcopy(providers.rows),attempted_sources=['arxiv']), {'arxiv':{'offset':100}}
    monkeypatch.setattr(academic_paging,'collect_page',collect)
    request={'query':'颗粒沉降分组检索','limit':None,'per_category_limit':200,'pagination_scope':'query'}
    first=await academic_search.run_literature_search(request)
    assert [item[0] for item in seen]==original[:1]
    assert len(first['continuation']['groups'])==2
    assert list(first['continuation']['groups'].values()).count(None)==1
    second=await academic_search.run_literature_search({**request,'continuation':first['continuation']})
    assert [item[0] for item in seen]==original and all(item[1] is None for item in seen)
    assert all(value is not None for value in second['continuation']['groups'].values())
    assert first['decomposed_queries']==second['decomposed_queries']==original
    assert len(second['continuation']['accepted']['预印本'])==45


@pytest.mark.asyncio
async def test_eligible_title_recall_streams_while_keyword_source_is_pending(providers, monkeypatch):
    from nodes.literature.tools import academic_paging

    waiting, release, preview = asyncio.Event(), asyncio.Event(), asyncio.Event()
    first, later = deepcopy(providers.rows[:2])
    first.source, later.source = "crossref", "arxiv"
    old = deepcopy(providers.rows[2])
    old.source, old.year = "crossref", 2018
    editorial, unrelated = deepcopy(providers.rows[-2:])
    editorial.source = unrelated.source = "crossref"
    calls, snapshots = [], []
    duplicate = deepcopy(first)
    duplicate.source, duplicate.abstract = "arxiv", ""

    def init_manager(self, **kwargs):
        self.on_results = kwargs["results_callback"]

    async def search_title(self, query, **kwargs):
        calls.append("title")
        return [first, old, editorial, unrelated]

    async def collect(manager, query, sources, *args):
        calls.append("page")
        waiting.set()
        await release.wait()
        manager.on_results([duplicate, later])
        return SearchResults([duplicate, later], attempted_sources=["arxiv"]), {}

    def on_progress(event):
        if event["stage"] == "partial_results":
            snapshots.append(event["partial_result"]["papers"])
            preview.set()

    monkeypatch.setattr(search_engines.CrossrefSearch, "search_title", search_title)
    monkeypatch.setattr(search_engines.SearchManager, "__init__", init_manager)
    monkeypatch.setattr(search_engines.SearchManager, "_merge_results", SearchManager._merge_results)
    monkeypatch.setattr(academic_paging, "collect_page", collect)
    request = {"query": "颗粒沉降有哪些研究？", "limit": None, "pagination_scope": "query", "per_category_limit": 200}
    task = asyncio.create_task(academic_search.run_literature_search(
        request, progress=on_progress, enabled_sources={"crossref", "arxiv"}, year_from=2024))
    try:
        await asyncio.wait_for(waiting.wait(), 3)
        await asyncio.wait_for(preview.wait(), 3)
        assert not task.done()
        assert [p["doi"] for p in snapshots[0]] == [first.doi]
        assert snapshots[0][0]["exact_title_match"] is False
    finally:
        release.set()
        final = await task
    assert {p["doi"] for p in final["papers"]} == {first.doi, later.doi}
    assert [p["abstract"] for p in snapshots[-1] if p["doi"] == first.doi] == [first.abstract]
    assert sorted(calls) == ["page", "title"]


@pytest.mark.asyncio
async def test_international_preview_skips_cached_cnki_even_on_exact_title(providers, monkeypatch):
    from nodes.literature.tools import academic_paging

    paper = deepcopy(providers.rows[0])
    paper.title, paper.source = "颗粒沉降", "cnki"
    providers.index.add_papers([paper])
    received = []

    async def collect(manager, query, sources, *args):
        assert "cnki" not in sources
        await asyncio.sleep(0)
        return SearchResults([]), {}

    monkeypatch.setattr(academic_paging, "collect_page", collect)
    await academic_search.run_literature_search(
        {"query": paper.title, "limit": None, "pagination_scope": "query", "per_category_limit": 200},
        progress=received.append)
    assert not [p for event in received if event["stage"] == "partial_results"
                for p in event["partial_result"]["papers"]]


@pytest.mark.asyncio
async def test_cancelling_search_waits_for_title_recall_without_publishing(providers, monkeypatch):
    from nodes.literature.tools import academic_paging

    waiting, cancelled = asyncio.Event(), asyncio.Event()
    received = []

    async def search_title(self, query, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def collect(manager, query, sources, *args):
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(search_engines.CrossrefSearch, "search_title", search_title)
    monkeypatch.setattr(academic_paging, "collect_page", collect)
    task = asyncio.create_task(academic_search.run_literature_search(
        {"query": "颗粒沉降", "limit": None, "pagination_scope": "query", "per_category_limit": 200},
        progress=received.append))
    await asyncio.wait_for(waiting.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled.is_set()
    assert all(event["stage"] != "partial_results" for event in received)


@pytest.mark.asyncio
async def test_review_withdraws_preview_during_slow_source(providers, monkeypatch):
    from nodes.literature.tools import academic_evidence, academic_paging

    plan, _ = academic_strategy.generate_academic_strategy("颗粒沉降")
    plan["study_requirements"] = [{"requirement": "study uses a simulation", "kind": "simulation"}]
    monkeypatch.setattr(academic_strategy, "generate_academic_strategy", lambda q: (deepcopy(plan), {}))
    monkeypatch.setattr(academic_evidence.sg, "LLM_CONFIG",
                        {"api_base": "https://example.invalid", "api_key": "test", "model": "test"})
    monkeypatch.setenv("ACADEMIC_EVIDENCE_REVIEW", "1")
    release, withdrawn = asyncio.Event(), asyncio.Event()
    paper = deepcopy(providers.rows[0])
    verdict_calls, snapshots = [], []

    async def verdict(*args, **kwargs):
        verdict_calls.append(1)
        review = {"id": 0, "concepts": [], "requirements": [
            {"index": 0, "verdict": "contradicted", "quote": "studied experimentally"}]}
        return {"choices": [{"message": {"content": json.dumps({"papers": [review]})}}]}

    def init_manager(self, **kwargs):
        self.on_results = kwargs["results_callback"]

    async def collect(manager, query, sources, *args):
        manager.on_results([paper])
        await release.wait()
        return SearchResults([paper], attempted_sources=["arxiv"]), {}

    def on_progress(event):
        if event["stage"] == "partial_results":
            snapshots.append([p["doi"] for p in event["partial_result"]["papers"]])
            if not snapshots[-1]:
                withdrawn.set()

    monkeypatch.setattr(academic_evidence, "request_completion", verdict)
    monkeypatch.setattr(search_engines.SearchManager, "__init__", init_manager)
    monkeypatch.setattr(academic_paging, "collect_page", collect)
    request = {"query": "颗粒沉降", "limit": None, "pagination_scope": "query", "per_category_limit": 200}
    task = asyncio.create_task(academic_search.run_literature_search(
        request, progress=on_progress, enabled_sources={"arxiv"}))
    try:
        await asyncio.wait_for(withdrawn.wait(), 3)
        assert not task.done()
        assert snapshots == [[paper.doi], []]
    finally:
        release.set()
        final = await task
    assert final["papers"] == [] and verdict_calls == [1]


@pytest.mark.asyncio
async def test_ui_and_e2e_preserve_cached_abstract_origin(providers):
    providers.rows[0].abstract = ""
    providers.rows[45].abstract = ""  # Duplicate candidate in another response.
    providers.index.add_papers([Paper(
        title="Particle sedimentation in viscous fluids 0", doi="10.1/particle-0",
        abstract="Particle sedimentation in viscous fluids was studied experimentally.",
        metadata_provenance={"abstract": "pubmed"},
    )])
    ui = await runtime.run_literature_search({"query": "颗粒沉降"})
    paper = next(p for p in ui["papers"] if p["doi"] == "10.1/particle-0")
    assert paper["metadata_provenance"]["abstract"] == "pubmed"
    state = SimpleNamespace(hook_state={})
    e2e = await _dispatch_search_papers(state, "颗粒沉降", max_results=30)
    pool = state.hook_state[academic_tool.POOL_KEY][e2e["search_id"]]["papers"]
    assert next(p for p in pool if p["doi"] == "10.1/particle-0")["metadata_provenance"]["abstract"] == "pubmed"


@pytest.mark.asyncio
async def test_disabled_crossref_never_runs_title_or_journal_recall(providers):
    await academic_search.run_literature_search({"query": "颗粒沉降"}, enabled_sources={"arxiv"})
    assert providers.crossref == []
    assert all(options["enabled_sources"] == {"arxiv"} for _, options in providers.queries)
    with pytest.raises(academic_search.AcademicSearchError, match="检索来源"):
        await academic_search.run_literature_search({"query": "test"}, enabled_sources=set())


@pytest.mark.asyncio
async def test_default_e2e_preserves_ui_exact_title_cache_policy(providers):
    title = "Sedimentation of a tracer"
    providers.index.add_papers([Paper(title=title, doi="10.1/cached-title", source="semantic_scholar")])
    ui = await runtime.run_literature_search({"query": title})
    state = SimpleNamespace(hook_state={})
    result = await academic_tool.search(state, title)
    pool = state.hook_state[academic_tool.POOL_KEY][result["search_id"]]["papers"]
    assert "10.1/cached-title" in {p["doi"] for p in pool}
    assert [p["doi"] for p in pool] == [p["doi"] for p in ui["papers"]]


@pytest.mark.asyncio
async def test_pipeline_error_contract_preserved(monkeypatch):
    async def fail(*args, **kwargs):
        raise academic_search.AcademicSearchError("strategy_translation_failed", "invalid plan", {"stage": "strategy"})
    monkeypatch.setattr(academic_search, "run_literature_search", fail)
    with pytest.raises(runtime.RequestError) as raised:
        await runtime.run_literature_search({"query": "x"})
    assert raised.value.code == "strategy_translation_failed"
    assert raised.value.details == {"stage": "strategy"}
    result = await _dispatch_search_papers(SimpleNamespace(hook_state={}), "x")
    assert result["status"] == "error" and result["code"] == "strategy_translation_failed"


@pytest.mark.asyncio
async def test_private_source_work_is_cancelled_with_search(monkeypatch):
    started, cancelled = asyncio.Event(), asyncio.Event()
    async def collect(*args, **kwargs):
        started.set()
        try: await asyncio.Event().wait()
        finally: cancelled.set()
    async def core(request, progress, **kwargs):
        progress({"stage": "search_plan", "search_plan": [{"zh": "颗粒沉降"}]})
        await started.wait()
        raise asyncio.CancelledError()
    monkeypatch.setattr(platform_sources, "collect_sources", collect)
    monkeypatch.setattr(academic_search, "run_literature_search", core)
    with pytest.raises(asyncio.CancelledError):
        await academic_tool.search(SimpleNamespace(hook_state={}), "x")
    assert cancelled.is_set()


def test_each_page_is_bounded_and_candidates_after_120_remain_readable():
    state = SimpleNamespace(hook_state={})
    snapshot = {"query": "q", "search_id": "s", "diagnostics": {},
                "papers": [{"doi": f"10.1/{i}", "title": str(i)} for i in range(160)]}
    for offset in range(0, 120, 30):
        page = academic_tool._page(state, snapshot, offset=offset, limit=30)
        assert len(page["papers"]) == 30
    assert page["next_offset"] == 120
    assert academic_tool._page(state, snapshot, offset=120)["papers"][0]["title"] == "120"
    assert academic_tool._page(state, snapshot, offset=150)["next_offset"] is None


@pytest.mark.asyncio
async def test_cnki_reuses_managed_jobs_and_keeps_school_records_separate(monkeypatch):
    monkeypatch.setenv("HARNESS_LITERATURE_ACCESS_FILE", "/test/capability.json")
    calls = []
    async def call(op, payload):
        calls.append((op, payload))
        if op == "school":
            return {"papers": [{"title": "Local paper", "doi": "10.1/private", "school_holdings": ["School"]}]}
        if op == "cnki_availability":
            return {"available": True}
        assert op == "cnki_submit"
        return {"id": "job", "state": "completed", "result": {"papers": [
            {"title": "知网题录", "doi": "10.1/cnki", "source": "cnki", "score": 0}]}}
    monkeypatch.setattr(platform_sources, "call", call)
    result = await platform_sources.collect_sources("问题", [{"zh": "颗粒沉降"}], cnki=True, school=True)
    assert [op for op, _ in calls].count("cnki_submit") == 1
    assert {p["doi"] for p in result["papers"]} == {"10.1/private", "10.1/cnki"}
    assert result["warnings"] == []


def test_federation_matches_ui_doi_or_normalized_title_year_rule():
    from shared.contrib.literature_federation import merge_channels, merge_school_papers
    public = [{"title": "Particle-Sedimentation", "doi": "10.1/x", "year": 2025, "score": .8},
              {"title": "Different", "doi": "10.1/y", "year": 2026, "score": .7}]
    cnki = [{"title": "Particle Sedimentation", "year": 2025, "abstract": "Abstract", "score": 0},
            {"title": "Alias", "doi": "https://doi.org/10.1/X", "year": 2025, "score": 0}]
    result = merge_channels(public, cnki)
    assert len(result) == 2 and result[0]["score"] == .8
    assert result[0]["abstract"] == "Abstract" and "abstract" not in public[0]
    assert [p["federated_rank"] for p in result] == [0, 1]
    school = [{"title": "Private", "doi": "10.1/s", "school_holdings": ["School"],
               "school_fulltext_url": None, "metadata_provenance": {"school_library": "School"}}]
    mixed = merge_school_papers({"papers": public*3}, school, limit=20)
    assert mixed["papers"][4]["doi"] == "10.1/s"


@pytest.mark.asyncio
async def test_pending_cnki_can_resume_without_replanning_or_public_retrieval(providers, monkeypatch):
    async def pending(*args, **kwargs):
        return {"papers": [], "warnings": [{"code": "cnki_pending"}],
                "sources": {"cnki": {"jobs": [{"id": "owned-job", "state": "working"}]}}}
    monkeypatch.setattr(platform_sources, "collect_sources", pending)
    state = SimpleNamespace(hook_state={})
    first = await academic_tool.search(state, "颗粒沉降")
    retrievals = len(providers.queries)
    async def finished(op, payload):
        assert op == "cnki_status" and payload == {"job_id": "owned-job"}
        return {"id": "owned-job", "state": "completed", "count": 1, "result": {"papers": [
            {"title": "颗粒沉降实验研究", "doi": "10.1/new-cnki", "source": "cnki", "year": 2025,
             "score": 0, "score_breakdown": {}}]}}
    monkeypatch.setattr(platform_sources, "call", finished)
    page = await academic_tool.read_candidates(state, first["search_id"], first["next_offset"], refresh_sources=True)
    assert len(providers.queries) == retrievals
    cnki = next(p for p in page["papers"] if p["doi"] == "10.1/new-cnki")
    assert cnki["quality_score"] is None and cnki["score_status"] == "not_scored"
    assert not any(w["code"] == "cnki_pending" for w in page["warnings"])
    assert page["candidate_count"] == 46


@pytest.mark.asyncio
async def test_unlimited_pipeline_rotates_groups_and_passes_their_own_cursors(providers, monkeypatch):
    from nodes.literature.tools import academic_paging
    plan = {"english_query": "particle sedimentation", "concept_groups": [["particle sedimentation"]],
            "bilingual_queries": [
                {"label": "主题", "en": "particle sedimentation", "zh": "颗粒沉降"},
                {"label": "实验", "en": "particle sedimentation AND experiment", "zh": "颗粒沉降 * 实验"}]}
    monkeypatch.setattr(academic_strategy, "generate_academic_strategy", lambda q: (deepcopy(plan), {}))
    calls = []
    async def page(manager, query, sources, limits, position):
        calls.append((query, position))
        batch = deepcopy(providers.rows[:1])
        batch[0].doi = f"10.1/page-{len(calls)}"
        remaining = {"arxiv": {"offset": 30}} if len(calls) == 1 else {}
        return SearchResults(batch, requested_sources=sources, attempted_sources=["arxiv"]), remaining
    monkeypatch.setattr(academic_paging, "collect_page", page)
    cursor = None
    ids = set()
    for _ in range(3):
        result = await academic_search.run_literature_search(
            {"query": "颗粒沉降", "limit": None, "continuation": cursor})
        ids.update(p["doi"] for p in result["papers"])
        cursor = result["continuation"]
    assert cursor is None and len(ids) == 3
    assert calls == [("particle sedimentation", None),
                     ("particle sedimentation AND experiment", None),
                     ("particle sedimentation", {"arxiv": {"offset": 30}})]
    assert providers.crossref == ["title"]


def test_school_merge_has_no_implicit_200_result_ceiling():
    from shared.contrib.literature_federation import merge_school_papers
    public = [{"title": f"Public {i}", "doi": f"10.1/p-{i}"} for i in range(250)]
    school = [{"title": f"School {i}", "doi": f"10.1/s-{i}"} for i in range(70)]
    result = merge_school_papers({"papers": public}, school, limit=None)
    assert len(result["papers"]) == 320


@pytest.mark.asyncio
async def test_category_paging_skips_a_full_journal_lane_but_continues_theses(providers,monkeypatch):
    from nodes.literature.tools import academic_paging
    from nodes.literature.tools.academic_paging import query_key
    from nodes.literature.tools.academic_categories import CATEGORIES
    calls=[]
    async def page(manager,query,sources,limits,position,*,category):
        calls.append(category)
        rows=deepcopy(providers.rows[:3])
        for p in rows:
            p.source='crossref'
            p.pub_type='journal-article' if category=='期刊文章' else 'dissertation'
        return SearchResults(rows,requested_sources=sources,attempted_sources=['crossref']),{'crossref':{'offset':3}}
    monkeypatch.setattr(academic_paging,'collect_page',page)
    request={'query':'颗粒沉降','limit':None,'per_category_limit':2}
    first=await academic_search.run_literature_search(request)
    assert first['total']==2
    cursor=first['continuation']
    assert len(cursor['groups'])==len(CATEGORIES)-1
    assert query_key('期刊文章\nparticle sedimentation') not in cursor['groups']
    # A journal cap must not consume either the Chinese journal or thesis slot.
    assert query_key('学位论文\nparticle sedimentation') in cursor['groups']
    cursor['groups']={query_key('学位论文\nparticle sedimentation'):None}
    providers.rows=[p for p in providers.rows if p.doi not in {row['doi'] for row in first['papers']}]
    second=await academic_search.run_literature_search({**request,'continuation':cursor})
    assert calls==['期刊文章','学位论文']
    assert second['continuation'] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["invalid_plan", "provider_error"])
async def test_optional_query_planner_cannot_block_original_query_retrieval(providers, monkeypatch, failure):
    def broken(question):
        if failure == "provider_error":
            raise TimeoutError("planning unavailable")
        return {"english_query": ""}, {"bilingual_plan_required": True, "translation_status": "invalid_output"}
    monkeypatch.setattr(academic_strategy, "generate_academic_strategy", broken)
    query = "particle sedimentation"
    result = await academic_search.run_literature_search({"query": query}, enabled_sources={"arxiv"})
    assert providers.queries[0][0] == query and result["papers"]
    assert result["strategy_diagnostics"]["direct_query"] is True
    assert any("原词" in flag for flag in academic_tool._coverage(result))
    assert result["strategy_diagnostics"]["query_provenance"] == {
        "origin": "user_query", "query": query, "translation_performed": False}
    assert any(w["code"] == "query_plan_unavailable" for w in result["warnings"])


@pytest.mark.asyncio
async def test_original_chinese_query_plan_does_not_claim_an_english_translation(monkeypatch):
    def unavailable(question): raise TimeoutError("offline planning")
    monkeypatch.setattr(academic_strategy, "generate_academic_strategy", unavailable)
    result = await academic_search.run_literature_search_plan({"query": "颗粒沉降"})
    assert result["search_plan"][0]["zh"] == "颗粒沉降"
    assert result["search_plan"][0]["en"] == ""
    assert result["strategy_diagnostics"]["query_provenance"]["translation_performed"] is False


@pytest.mark.asyncio
async def test_only_a_survey_gets_one_writing_prompt_and_no_extra_queries(providers, tmp_path):
    from core.state import State
    from core.tool_request import ToolRequest

    request = ToolRequest()
    args = dict(query="particle sedimentation", topic="settling", include_cnki=False)
    state = State.new("literature", tmp_path)
    first = await request.execute("search_papers", state, args)
    assert "引言" in first["survey_guidance"] and "方法" in first["survey_guidance"]
    more = await request.execute("read_literature_candidates", state,
                                 {"search_id": first["search_id"], "offset": first["next_offset"]})
    assert more["papers"] and "survey_guidance" not in more
    queries = len(providers.queries)
    assert queries > 0
    again = await request.execute("search_papers", state, args)
    assert "survey_guidance" not in again
    for mode in ("targeted_lookup", "method_lookup", "contradiction_check", "landscape"):
        state = State.new("literature", tmp_path)
        state.hook_state["_request_mode"] = mode
        limited = dict(args, topic_search_limit=1) if mode == "landscape" else args
        result = await request.execute("search_papers", state, limited)
        assert "survey_guidance" not in result
        assert result["candidate_count"] == first["candidate_count"]
        assert [p["doi"] for p in result["papers"]] == [p["doi"] for p in first["papers"]]
    assert len(providers.queries) == 6 * queries


@pytest.mark.asyncio
async def test_explicit_sources_bound_metadata_lookups_for_incomplete_papers(providers, monkeypatch):
    # A DOI without an abstract exercises candidate, final and slow enrichment.
    providers.rows[:] = [providers.rows[0]]
    providers.rows[0].abstract = ""
    lookups = []

    async def enrich(self, papers, sources):
        lookups.extend(sources)

    monkeypatch.setattr(search_engines.SearchManager, "_enrich_metadata_cross_source", enrich)
    state = SimpleNamespace(hook_state={})
    result = await _dispatch_search_papers(state, "particle sedimentation", only_sources=["arxiv"])
    assert result["returned_sources"] == ["arxiv"]
    assert set(lookups) <= {"arxiv"}
