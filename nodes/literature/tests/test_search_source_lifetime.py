"""A lookup must not restart sources or mutate the index after returning."""
import asyncio
from types import SimpleNamespace

import pytest

from nodes.literature.tools import search_engines as engines


@pytest.mark.asyncio
@pytest.mark.parametrize("persist", [False, True])
@pytest.mark.parametrize("outcome", ["empty", "failed"])
async def test_search_does_not_requery_successful_sources_after_client_closed(
        monkeypatch, tmp_path, persist, outcome):
    requests, writes = [], []
    index = SimpleNamespace(add_papers=lambda papers, query: writes.append([p.title for p in papers]))
    monkeypatch.setenv("HARNESS_LITERATURE_HOME", str(tmp_path))
    from nodes.literature.tools import local_index
    monkeypatch.setattr(local_index, "LocalPaperIndex", lambda: index)
    for name in ("crossref", "semantic_scholar", "openalex"):
        monkeypatch.setitem(engines.SEARCH_ENGINES[name], "enabled", True)

    async def query_engine(self, query, limit, **options):
        label = {engines.SemanticScholarSearch: "semantic_scholar", engines.CrossrefSearch: "crossref",
                 engines.OpenAlexSearch: "openalex"}[type(self)]
        requests.append((label, self.client.is_closed))
        if label == "semantic_scholar":
            if outcome == "failed":
                raise ValueError("upstream test failure")
            return []
        return [engines.Paper(title="Ice pressure" if label == "crossref" else "Channel flow",
                              source=label, venue="Water", year=2024)]

    for engine in (engines.CrossrefSearch, engines.OpenAlexSearch, engines.SemanticScholarSearch):
        monkeypatch.setattr(engine, "search", query_engine)
    manager = engines.SearchManager()
    result = await manager.search_all(
        "pressure under the winter ice", enabled_sources={"crossref", "openalex", "semantic_scholar"},
        include_local_catalog=False, use_query_cache=False, persist_results=persist, enrich_metadata=False)
    # Let scheduled work run before checking that the returned batch is final.
    for _ in range(4):
        await asyncio.sleep(0)
    assert sorted(requests) == [("crossref", False), ("openalex", False), ("semantic_scholar", False)]
    assert sorted(p.title for p in result) == ["Channel flow", "Ice pressure"]
    assert writes == ([[p.title for p in result]] if persist else [])
