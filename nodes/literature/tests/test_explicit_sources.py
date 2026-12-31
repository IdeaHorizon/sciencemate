"""An explicit source limit is distinct from the document's format and topic."""
from types import SimpleNamespace

import pytest

from nodes.literature.tools import academic_search, academic_tool, platform_sources, search_papers
from nodes.literature.tools.search_engines import Paper, SearchResults


@pytest.fixture
def calls(monkeypatch):
    log = SimpleNamespace(public=[], private=[], unavailable=set())
    rows = [("arxiv", "Latency for small batches"), ("crossref", "Peak memory"),
            ("openalex", "Latency for large batches")]

    def deliver(sources):
        log.public.append(sources)
        return [dict(title=t, source=s, year=2025) for s, t in rows
                if s not in log.unavailable and (sources is None or s in sources)]

    async def question(request, progress, *, enabled_sources, **kwargs):
        progress({"stage": "search_plan", "search_plan": []})
        return dict(papers=deliver(enabled_sources), attempted_sources=sorted(enabled_sources or []),
                    unavailable_sources=sorted(log.unavailable))

    class Manager:
        def __init__(self, *, use_local_index=True):
            self.local_index = None

        async def search_all(self, query, *, enabled_sources, **kwargs):
            return SearchResults([Paper(**p) for p in deliver(enabled_sources)],
                                 requested_sources=enabled_sources, attempted_sources=enabled_sources,
                                 unavailable_sources=log.unavailable)

    async def school(command, request):
        assert command == "school"
        log.private.append(request["query"])
        return {"papers": [dict(title="School holdings", source="Campus Catalogue",
                                metadata_provenance={"school_library": "Campus Catalogue"})]}

    monkeypatch.setattr(academic_search, "run_literature_search", question)
    monkeypatch.setattr(search_papers, "SearchManager", Manager)
    monkeypatch.setenv("HARNESS_LITERATURE_ACCESS_FILE", "simulation")
    monkeypatch.setattr(platform_sources, "call", school)
    return log


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["question", "keywords"])
@pytest.mark.parametrize("unavailable", [False, True])
async def test_restricted_search_and_readback_never_expand_sources(calls, mode, unavailable):
    if unavailable:
        calls.unavailable.add("arxiv")
    state = SimpleNamespace(hook_state={})
    page = await search_papers._dispatch_search_papers(
        state, "Compare latency and peak memory", query_mode=mode, only_sources=["arxiv"])
    assert calls.public == [{"arxiv"}] and not calls.private
    assert page["requested_sources"] == page["attempted_sources"] == ["arxiv"]
    assert page["unavailable_sources"] == (["arxiv"] if unavailable else [])
    assert page["returned_sources"] == ([] if unavailable else ["arxiv"])
    assert page["candidate_count"] == int(not unavailable)
    again = await academic_tool.read_candidates(state, page["search_id"], offset=0)
    assert again["only_sources"] == ["arxiv"] and again["papers"] == page["papers"]
    assert len(calls.public) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", [academic_tool.search, search_papers._search_papers])
async def test_direct_call_also_limits_requests_before_sending(calls, entry):
    state = SimpleNamespace(hook_state={})
    result = await entry(state, "Compare latency and memory", only_sources=["arxiv"])
    assert calls.public == [{"arxiv"}] and not calls.private
    assert result["returned_sources"] == ["arxiv"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["question", "keywords"])
async def test_old_switches_keep_their_defaults_and_no_inference_from_format(calls, mode):
    state = SimpleNamespace(hook_state={})
    flags = {"query_mode": mode, "include_arxiv": True}
    for query in ("Compare latency and peak memory", "Compare both metrics in arXiv style",
                  "Focus on peak memory", "Write a short English brief"):
        page = await search_papers._dispatch_search_papers(state, query, **flags)
        assert calls.public[-1] == {"arxiv", "cnki", "crossref", "openalex", "semantic_scholar"}
        assert set(page["returned_sources"]) == {"arxiv", "crossref", "openalex"}
        assert "only_sources" not in page


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [[], ["typo"], ["arxiv", "unknown"], "arxiv", [None]])
async def test_invalid_source_lists_and_contradictory_flags_fail_before_search(calls, bad):
    state = SimpleNamespace(hook_state={})
    for kwargs in ({"only_sources": bad}, {"only_sources": ["arxiv"], "include_crossref": True}):
        result = await search_papers._dispatch_search_papers(state, "X and Y", **kwargs)
        assert result["code"] == "invalid_sources"
    assert not calls.public and not calls.private


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["question", "keywords"])
@pytest.mark.parametrize("mixed", [True, False])
async def test_institution_only_or_with_public_sources_keeps_permission_boundary(calls, mode, mixed, monkeypatch):
    allowed = ["school_library"] + (["arxiv"] if mixed else [])
    state = SimpleNamespace(hook_state={})
    page = await search_papers._dispatch_search_papers(state, "paper", query_mode=mode, only_sources=allowed)
    assert calls.public == ([{"arxiv"}] if mixed else [])
    assert calls.private == ["paper"]
    assert page["requested_sources"] == page["returned_sources"] == sorted(allowed)
    monkeypatch.delenv("HARNESS_LITERATURE_ACCESS_FILE")
    denied = await search_papers._dispatch_search_papers(state, "other", query_mode=mode, only_sources=["school_library"])
    assert denied["unavailable_sources"] == ["school_library"]
    assert not denied["papers"] and calls.private == ["paper"]
    assert calls.public == ([{"arxiv"}] if mixed else [])
