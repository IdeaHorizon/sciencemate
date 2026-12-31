"""Exact preprint identity survives SQLite, search reuse and old index layouts."""

import sqlite3

import pytest

from nodes.literature.tools import academic_search, local_index
from nodes.literature.tools.search_engines import Paper


def candidate(identifier, doi, abstract):
    return Paper(
        title="Wetting fronts",
        year=2025,
        source="arxiv",
        doi=doi,
        url="https://arxiv.org/abs/" + identifier,
        abstract=abstract,
    )


@pytest.mark.parametrize("doi", ["", "10.1000/published"])
@pytest.mark.parametrize("reverse", [False, True])
def test_preprint_rows_do_not_exchange_titles_or_abstracts(tmp_path, doi, reverse):
    path = str(tmp_path / "papers.db")
    records = [
        candidate("2501.90001", doi, "A"),
        candidate("2501.90002", doi, "Longer result B"),
        candidate("2501.90002v1", doi, "First revision"),
        candidate("2501.90002v2", doi, "Revised"),
    ]
    if reverse:
        records.reverse()
    expected = {(p.url, p.doi, p.abstract) for p in records}
    assert local_index.LocalPaperIndex(path).add_papers(records) == (4, 0)
    index = local_index.LocalPaperIndex(path)
    assert {(p.url, p.doi, p.abstract) for p in index.search_local("Wetting fronts")} == expected
    assert {
        (p.url, p.doi, p.abstract) for p in index.get_papers_by_identity(records).values()
    } == expected
    for record in records:
        (found,) = index.get_papers_by_identity([record]).values()
        assert found.abstract == record.abstract
    assert not index.get_papers_by_identity([candidate("2501.90003", doi, "")])


@pytest.mark.parametrize("doi", ["", "10.1000/published"])
def test_historical_preprint_row_remains_readable_but_cannot_fill_another_record(tmp_path, doi):
    path = str(tmp_path / "papers.db")
    index = local_index.LocalPaperIndex(path)
    old = candidate("2501.90001", doi, "Original, complete abstract")
    other = candidate("2501.90002", doi, "B")
    plain = Paper(title=old.title, doi=doi, abstract="Unrelated")
    legacy = doi or "hash:" + index._title_hash(old.title)
    with sqlite3.connect(path) as db:
        # Simulate a database written before bibliographic IDs were stored
        # independently of the uniqueness constraint.
        db.execute("ALTER TABLE paper_index DROP COLUMN source_doi")
        db.execute("ALTER TABLE paper_index DROP COLUMN arxiv_id")
        db.execute(
            "INSERT INTO paper_index(title,doi,url,abstract) VALUES(?,?,?,?)",
            (old.title, legacy, old.url, old.abstract),
        )
    index = local_index.LocalPaperIndex(path)
    (found,) = index.get_papers_by_identity([old]).values()
    assert found.abstract == old.abstract and found.doi == doi
    assert not index.get_papers_by_identity([other, plain])
    assert index.add_papers([other, plain, old]) == (3, 0)
    reopened = local_index.LocalPaperIndex(path)
    for record in (old, other, plain):
        (found,) = reopened.get_papers_by_identity([record]).values()
        assert (found.url, found.doi, found.abstract) == (record.url, record.doi, record.abstract)
    assert len(reopened.search_local("Wetting fronts")) == 3


@pytest.mark.parametrize("doi", ["", "10.1000/published"])
def test_index_reuse_and_archive_restore_only_the_selected_preprint(tmp_path, monkeypatch, doi):
    from types import SimpleNamespace

    from nodes.literature.tools import archive_papers, search_papers

    path = tmp_path / "papers.db"
    index = local_index.LocalPaperIndex(str(path))
    monkeypatch.setattr(local_index, "INDEX_DB", path)
    records = [
        candidate("2501.90001", doi, "A"),
        candidate("2501.90002", doi, "Longer text from B"),
    ]
    index.add_papers(records)
    requests = [
        Paper(title=p.title, doi=doi, pdf_url=p.url.replace("/abs/", "/pdf/")) for p in records
    ]
    search_papers._reuse_local_indexes(SimpleNamespace(local_index=index), requests)
    assert [p.abstract for p in requests] == ["A", "Longer text from B"]
    for p in records:
        selected = {"title": p.title, "arxiv_id": p.url.rsplit("/", 1)[-1], "doi": doi}
        assert archive_papers._restore_original_metadata(selected)
        assert selected["abstract"] == p.abstract


def test_translation_records_keep_bare_ids_and_reject_conflicts(tmp_path):
    index = local_index.LocalPaperIndex(str(tmp_path / "papers.db"))
    common = {"title": "Wetting fronts", "year": 2025, "doi": "10.1000/published"}
    index.record_paper_translations(
        [
            dict(common, arxiv_id="2501.90001", abstract="A"),
            dict(common, arxiv_id="2501.90002", abstract="B"),
            dict(
                common, arxiv_id="2501.90003", url="https://arxiv.org/abs/2501.90004", abstract="C"
            ),
        ]
    )
    papers = index.search_local("Wetting fronts")
    rows = [academic_search._index_paper(p, "wetting") for p in papers]
    assert {(p["arxiv_id"], p["abstract"]) for p in rows} == {
        ("2501.90001", "A"),
        ("2501.90002", "B"),
    }
