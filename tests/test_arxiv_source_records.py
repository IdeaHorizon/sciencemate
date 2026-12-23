"""A preview must not become the source of a later arXiv citation (#1673)."""
from collections import OrderedDict
from unittest.mock import AsyncMock

import httpx
import pytest

from shared.tools import papers


@pytest.mark.asyncio
@pytest.mark.parametrize(("length", "count"), [(600, 5), (601, 5), (600, 6), (720, 8), (0, 0)])
async def test_arxiv_preserves_the_atom_record_on_parse_and_cache_hit(
    monkeypatch, length, count,
):
    summary = "中" * (length - 2) + "\nZ" if length else ""
    authors = [f"作者 {i}" for i in range(count)]
    names = "".join(f"<author><name>{name}</name></author>" for name in authors)
    atom = f"""<feed xmlns="http://www.w3.org/2005/Atom">
      <entry><id>https://arxiv.org/abs/2501.90001v2</id><title>First</title>
      <summary>{summary}</summary>{names}</entry>
      <entry><id>https://arxiv.org/abs/2501.90002</id><title>Next</title></entry>
    </feed>"""
    get = AsyncMock(return_value=httpx.Response(200, text=atom))
    monkeypatch.setattr(papers, "_CACHE", OrderedDict())
    monkeypatch.setattr(papers, "_arxiv_throttle", AsyncMock())
    monkeypatch.setattr(papers, "_http_get_with_retry", get)

    first = await papers._arxiv_search(None, "query")
    cached = await papers._arxiv_search(None, "query")
    assert cached["cached"] and cached["cache_hits_for_this_query"] == 1
    get.assert_awaited_once()
    for result in (first, cached):
        top, next_paper = result["papers"]
        assert top["arxiv_id"] == "2501.90001v2"
        assert top["abstract"] == summary
        assert top["authors"] == authors
        assert next_paper["arxiv_id"] == "2501.90002"
        assert next_paper["abstract"] == "" and next_paper["authors"] == []
