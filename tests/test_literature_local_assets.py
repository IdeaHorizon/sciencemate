from __future__ import annotations

import sqlite3
from urllib.parse import parse_qs, urlsplit

import pytest

from nodes.literature.tools.literature_catalog import upsert_paper
from platform_runtime import _local_literature_assets


def test_academic_search_returns_archived_figure_urls(tmp_path, monkeypatch) -> None:
    literature_home = tmp_path / "literature"
    papers_root = literature_home / "papers"
    article = papers_root / "10.1234__search-figure"
    figure = article / "figure" / "result.webp"
    figure.parent.mkdir(parents=True)
    figure.write_bytes(b"webp")
    monkeypatch.setenv("HARNESS_LITERATURE_HOME", str(literature_home))

    upsert_paper(
        papers_root,
        {
            "doi": "10.1234/search-figure",
            "title": "Search result with a local figure",
            "article_dir": str(article),
            "image": {"status": "available", "path": str(figure)},
        },
    )

    assets = _local_literature_assets([{"doi": "10.1234/search-figure"}])
    assert assets["10.1234/search-figure"]["local_figure_urls"] == [
        "/api/v1/literature/asset?doi=10.1234%2Fsearch-figure&kind=figure&name=result.webp"
    ]


@pytest.mark.asyncio
async def test_platform_links_and_offline_catalog_preserve_exact_preprint(tmp_path, monkeypatch):
    from nodes.literature.tools import academic_search, literature_catalog
    from nodes.literature.tools.search_engines import SearchManager
    from platform_runtime import run_literature_search

    home = tmp_path / "literature"
    root = home / "papers"
    monkeypatch.setenv("HARNESS_LITERATURE_HOME", str(home))
    common = {"title": "Wetting fronts", "doi": "10.1000/published"}
    papers = [dict(common, arxiv_id=identifier)
              for identifier in ("2501.90001", "2501.90002", "2501.90002v1")]
    papers.extend([common, {"title": common["title"], "arxiv_id": "2501.90001"},
                   {"title": common["title"], "arxiv_id": "2501.90002v1"}])
    for index, paper in enumerate(papers):
        folder = root / f"paper-{index}"
        path = folder / "paper" / "document.pdf"
        path.parent.mkdir(parents=True)
        path.write_bytes(str(index).encode())
        upsert_paper(root, dict(paper, article_dir=str(folder), pdf_path=str(path)))

    async def search(*args):
        conflict = dict(common, arxiv_id="2501.90001", url="https://arxiv.org/abs/2501.90002")
        return {"papers": [*papers, conflict, dict(common, arxiv_id="2501.90003")]}

    monkeypatch.setattr(academic_search, "run_literature_search", search)
    result = await run_literature_search({})
    assert all(p["local_pdf_url"] is None for p in result["papers"][-2:])
    with sqlite3.connect(literature_catalog.catalog_path(root)) as db:
        for index, item in enumerate(result["papers"][:-2]):
            link = item["local_pdf_url"]
            key = parse_qs(urlsplit(link).query)["doi"][0]
            row = db.execute("SELECT article_dir FROM papers WHERE doi=?", (key,)).fetchone()
            assert row == (str(root / f"paper-{index}"),)
    manager = SearchManager.__new__(SearchManager)
    offline = manager._search_shared_catalog("Wetting fronts")
    expected = {(p.get("doi", ""), p.get("arxiv_id", "")) for p in papers}
    assert {(p.doi, p.arxiv_id) for p in offline} == expected


def test_legacy_catalog_never_supplies_pdf_for_a_different_candidate(tmp_path, monkeypatch):
    from nodes.literature.tools import literature_catalog
    from shared.contrib.literature_identity import content_key

    home = tmp_path / "literature"
    root = home / "papers"
    monkeypatch.setenv("HARNESS_LITERATURE_HOME", str(home))
    old = {"doi": "10.1000/published", "arxiv_id": "2501.90001", "title": "Wetting fronts"}
    article = root / "old"
    pdf = article / "paper" / "original.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"old paper")
    upsert_paper(root, dict(old, article_dir=str(article), pdf_path=str(pdf)))
    with sqlite3.connect(literature_catalog.catalog_path(root)) as db:
        db.execute("UPDATE papers SET doi=?", (old["doi"],))
    assets = _local_literature_assets([old, dict(old, arxiv_id="2501.90002"), {"doi": old["doi"]}])
    assert set(assets) == {content_key(old)}
    assert assets[content_key(old)]["local_pdf_url"]
