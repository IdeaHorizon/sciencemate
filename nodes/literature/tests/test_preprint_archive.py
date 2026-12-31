"""Publication identity across search, archive and source verification."""
import json
from pathlib import Path

import pytest

from core.state import State
from shared.contrib.literature_identity import PublicationIdentityIndex
from nodes.literature.tools import academic_tool, archive_papers as archive, reading, scihub_fetcher as fetch


def paper(identifier="2501.90001", **more):
    return {"title": "Wetting fronts", "source": "arxiv", "arxiv_id": identifier, "year": 2025, **more}


@pytest.mark.parametrize("reverse", [True, False])
def test_preprint_metadata_never_crosses_ids_or_versions(tmp_path, reverse):
    papers = [paper(abstract="A", authors=["Alice"]),
              paper("2501.90002", abstract="Longer result B", authors=["Bruce"]),
              paper("2501.90002v1", abstract="Version one", authors=["Chen"]),
              paper("2501.90002v2", abstract="Version two", authors=["Dana"])]
    if reverse:
        papers.reverse()
    index = PublicationIdentityIndex()
    for row in papers:
        assert index.find(row) is None
        index.remember(row)
    assert index.find(paper(title="Renamed", year=2026))["abstract"] == "A"
    assert index.find({"title": "Wetting fronts", "year": 2025}) is None
    assert len({archive._article_dir_name(p) for p in papers}) == len(papers)
    state = State.new("literature", tmp_path / "runs")
    returned = academic_tool.first_page(state, "water", papers, {}, 5)["papers"]
    assert [(p["arxiv_id"], p["abstract"], p["authors"]) for p in returned] == [
        (p["arxiv_id"], p["abstract"], p["authors"]) for p in papers]


@pytest.mark.parametrize("other", ["2501.90001v2", "2501.90002v1", "2501.90001"])
def test_publication_doi_cannot_collapse_different_preprint_files(tmp_path, other):
    doi = "10.1000/published"
    first = paper("2501.90001v1", doi=doi, abstract="A")
    second = paper(other, doi=doi, abstract="Different text")
    idx = PublicationIdentityIndex()
    idx.remember(first)
    assert idx.find(second) is None
    assert idx.find(dict(first, title="Revised title")) is first
    assert idx.find(dict(first, doi="10.1000/different")) is None
    assert archive._article_dir_name(first) != archive._article_dir_name(second)
    state = State.new("literature", tmp_path / "runs")
    rows = academic_tool.first_page(state, "wetting", [first, second], {}, 2)["papers"]
    assert [r["doi"] for r in rows] == [doi, doi]
    assert [r["abstract"] for r in rows] == ["A", "Different text"]
    assert academic_tool.delivery_key(first) != academic_tool.delivery_key(second)


def test_preprint_links_and_bare_id_share_a_versioned_record(tmp_path):
    index = PublicationIdentityIndex()
    row = paper("2501.90001v2")
    index.remember(row)
    urls = [dict(url="https://arxiv.org/abs/2501.90001v2"),
            dict(pdf_url="https://arxiv.org/pdf/2501.90001v2.pdf"),
            dict(doi="10.48550/arXiv.2501.90001", arxiv_id="2501.90001v2")]
    papers = [row] + [dict(title="New title", **r) for r in urls]
    assert all(index.find(p) is row for p in papers)
    assert len({archive._article_dir_name(p) for p in papers}) == 1
    assert academic_tool.first_page(State.new("literature", tmp_path), "q", papers, {}, 4)["candidate_count"] == 1


@pytest.mark.parametrize("reverse", [False, True])
def test_distinct_preprints_are_not_joined_through_a_journal_doi(tmp_path, reverse):
    from shared.contrib.literature_federation import merge_channels

    doi = "10.1000/published"
    first = paper(doi=doi, abstract="A")
    second = paper("2501.90002", doi=doi, abstract="Longer text from B")
    if reverse:
        first, second = second, first
    journal = {"doi": doi, "source": "crossref", "title": first["title"], "year": 2025}
    index = PublicationIdentityIndex()
    index.remember(first)
    assert index.find(second) is None
    assert archive._article_dir_name(first) != archive._article_dir_name(second)
    assert academic_tool.delivery_key(first) != academic_tool.delivery_key(second)
    for batch in ([first, second], [first, journal, second], [journal, first, second]):
        rows = academic_tool.first_page(State.new("literature", tmp_path), "q", batch, {}, 4)
        for papers in (rows["papers"], merge_channels(batch)):
            explicit = [(row["arxiv_id"], row["abstract"]) for row in papers if row.get("arxiv_id")]
            assert explicit == [(row["arxiv_id"], row["abstract"]) for row in (first, second)]
    # A single unambiguous preprint still contributes its metadata to the journal hit.
    for pair in ([first, journal], [journal, first]):
        rows = academic_tool.first_page(State.new("literature", tmp_path), "q", pair, {}, 4)
        assert rows["candidate_count"] == 1
        assert rows["papers"][0]["arxiv_id"] == first["arxiv_id"]
        merged, = merge_channels(pair)
        assert merged["arxiv_id"] == first["arxiv_id"]


def test_journal_doi_does_not_share_catalog_assets_between_unversioned_preprints(tmp_path):
    import sqlite3

    from nodes.literature.tools import literature_catalog as catalog

    doi = "10.1000/published"
    first = paper(doi=doi, pdf_path="a.pdf")
    second = paper("2501.90002", doi=doi, pdf_path="b.pdf")
    catalog.upsert_paper(tmp_path, first)
    catalog.upsert_papers(tmp_path, [second, first])
    with sqlite3.connect(catalog.catalog_path(tmp_path)) as db:
        rows = db.execute("SELECT metadata_json, pdf_path FROM papers").fetchall()
    assert {(json.loads(meta)["arxiv_id"], path) for meta, path in rows} == {
        ("2501.90001", "a.pdf"), ("2501.90002", "b.pdf")}


@pytest.fixture
def storage(tmp_path, monkeypatch):
    for mod in (archive, fetch):
        monkeypatch.setattr(mod, "paper_cache_dir", lambda path=None: str(path or tmp_path))
    monkeypatch.setattr(archive, "fetch_paper_image_url", lambda *a, **kw: {})
    monkeypatch.setattr(archive, "extract_paper_image", lambda *a, **kw: {"status": "not_requested"})
    return State.new("literature", tmp_path / "runs")


@pytest.mark.asyncio
async def test_shared_journal_doi_keeps_each_archived_document_readable(storage, monkeypatch):
    from nodes.literature.tests.test_public_reading import pdf_bytes

    doi = "10.1000/published"
    identifiers = ("2501.90001", "2501.90002", "2501.90002v1")
    records = [paper(identifier, doi=doi) for identifier in identifiers]
    calls = []

    def obtain(identifier, dest):
        calls.append(identifier)
        path = Path(dest) / "download.pdf"
        path.write_bytes(pdf_bytes("Wetting fronts", f"arXiv:{identifier}\n{doi}"))
        return str(path)

    monkeypatch.setattr(fetch, "fetch_arxiv_pdf", obtain)
    monkeypatch.setattr(fetch, "legacy_paper_path", lambda *_: "")
    monkeypatch.setattr(fetch.httpx.Client, "get",
                        lambda *_a, **_kw: pytest.fail("unexpected network call"))
    for batch in (records, records[::-1]):
        out = await archive._archive_papers(storage, json.dumps(batch), "test")
        rows = reading._manifest(storage, out["artifact_id"])["papers"]
        assert len({row["pdf_path"] for row in rows}) == len(records)
        for row in rows:
            assert row["doi"] == doi
            assert "arXiv:" + row["arxiv_id"] in reading._page(row, 1)[0].splitlines()
    assert calls == [row["arxiv_id"] for row in records]


@pytest.mark.asyncio
@pytest.mark.parametrize("fields,identifier", [
    ({"arxiv_id": "2501.90001"}, "2501.90001"),
    ({"url": "https://arxiv.org/abs/2501.90001v2"}, "2501.90001v2"),
    ({"arxiv_url": "https://arxiv.org/pdf/2501.90001v2.pdf"}, "2501.90001v2"),
    ({"arxiv_id": "arXiv:physics/0601001v1"}, "physics/0601001v1"),
])
async def test_archive_requests_exact_preprint_version_and_reports_real_attempts(storage, monkeypatch, fields, identifier):
    calls = []
    monkeypatch.setattr(fetch, "fetch_arxiv_pdf", lambda n, dest: calls.append(n) or "")
    row = dict(title="Wetting fronts", source="arxiv", abstract="Untrusted summary", **fields)
    out = await archive._archive_papers(storage, json.dumps([row]), "test")
    record, = json.loads(storage.read_artifact(out["artifact_id"])["content"])["papers"]
    assert calls == [identifier] and record["arxiv_id"] == identifier
    assert not record["abstract"]
    assert record["fulltext_status"] == "fetch_failed"
    assert out["reading"][0]["standard_attempts"] == [{"source": "arxiv", "outcome": "fetch_failed"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("fields,reason", [
    ({"arxiv_id": "../../path"}, "invalid_arxiv_id"),
    ({"arxiv_id": "2501.90001v2", "url": "https://arxiv.org/abs/2501.90001v1"}, "conflicting_arxiv_id"),
    ({"arxiv_id": "2501.90001", "pdf_url": "https://arxiv.org/pdf/2501.90002"}, "conflicting_arxiv_id"),
    ({}, "missing_arxiv_id"),
])
async def test_unusable_record_cannot_overwrite_a_paper_or_claim_a_network_failure(storage, monkeypatch, fields, reason):
    monkeypatch.setattr(fetch, "fetch_arxiv_pdf", lambda *a: pytest.fail("unusable id"))
    out = await archive._archive_papers(storage, json.dumps([dict(title="Example", source="arxiv", **fields)]), "test")
    row, = json.loads(storage.read_artifact(out["artifact_id"])["content"])["papers"]
    assert not row["fetch_attempted"] and row["fulltext_status"] == "unavailable"
    assert row["fulltext_reason"] == reason and not row.get("pdf_path")
    assert out["reading"][0]["standard_attempts"] == [{"source": "arxiv", "outcome": reason}]


@pytest.mark.asyncio
@pytest.mark.parametrize("marker,accepted", [
    ("arXiv:2501.90001v2", True), ("arXiv:2501.90002v2", False), ("arXiv:2501.90001v1", False),
])
async def test_archived_pdf_must_not_contradict_explicit_preprint(storage, monkeypatch, marker, accepted):
    from nodes.literature.tests.test_public_reading import pdf_bytes

    def obtain(identifier, dest):
        path = Path(dest) / "download.pdf"
        path.write_bytes(pdf_bytes("Wetting fronts", marker))
        return str(path)

    monkeypatch.setattr(fetch, "fetch_arxiv_pdf", obtain)
    out = await archive._archive_papers(storage, json.dumps([paper("2501.90001v2")]), "test")
    row, = reading._manifest(storage, out["artifact_id"])["papers"]
    assert bool(row["pdf_path"]) == accepted
    if accepted:
        assert reading._page(row, 1)[0].find(marker) >= 0
    else:
        assert out["reading"][0]["standard_attempts"][0]["outcome"] == "arxiv_id_mismatch"
        assert row["reading_state"] == "metadata_only"


@pytest.mark.parametrize("doi", ["", "10.1000/published"])
def test_legacy_preprint_must_match_its_record_on_disk(storage, tmp_path, doi):
    row = paper(doi=doi)
    legacy = tmp_path / archive._article_dir_name({"title": row["title"], "doi": doi})
    path = legacy / "paper" / "saved.pdf"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"old")
    index = legacy / "index" / "index.json"
    index.parent.mkdir()
    row.update(fulltext_status="downloaded", pdf_path=str(path))
    index.write_text(json.dumps(row))
    assert reading._pdf_path(row) == path
    for other in [dict(row, arxiv_id="2501.90002"), dict(row, arxiv_id="2501.90001v2"), {}]:
        index.write_text(json.dumps(other))
        with pytest.raises(ValueError, match="identity"):
            reading._pdf_path(row)
    assert path.read_bytes() == b"old"


@pytest.mark.parametrize("doi", ["", "10.1000/published"])
def test_new_metadata_cannot_rewrite_an_old_preprint_directory(storage, tmp_path, doi):
    incoming = {"title": "Wetting fronts", "doi": doi, "abstract": "Journal"}
    legacy = tmp_path / archive._article_dir_name(incoming)
    pdf = legacy / "paper" / "preprint.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"old preprint")
    index = legacy / "index" / "index.json"
    index.parent.mkdir()
    old = paper(doi=doi, abstract="Original preprint", fulltext_status="downloaded",
                pdf_path=str(pdf))
    index.write_text(json.dumps(old))
    for _ in range(2):
        new, = archive.archive_indexes_only([incoming], str(tmp_path))
        assert new["abstract"] == "Journal"
        assert not new.get("arxiv_id") and not new.get("pdf_path")
        assert Path(new["article_dir"]) != legacy
        assert json.loads(index.read_text()) == old
        assert reading._pdf_path(old) == pdf
        with pytest.raises(ValueError):
            reading._pdf_path(dict(incoming, fulltext_status="downloaded", pdf_path=str(pdf)))


@pytest.mark.parametrize("batch", [False, True])
def test_journal_refresh_preserves_legacy_catalog_preprint_without_inheriting_it(tmp_path, batch):
    import sqlite3

    from nodes.literature.tools import literature_catalog as catalog

    doi = "10.1000/published"
    fresh = {"title": "Wetting fronts", "doi": doi}
    old = paper(doi=doi, pdf_path="preprint.pdf")
    catalog.upsert_paper(tmp_path, old)
    with sqlite3.connect(catalog.catalog_path(tmp_path)) as db:
        db.execute("UPDATE papers SET doi=?", (doi,))
    if batch:
        catalog.upsert_papers(tmp_path, [fresh])
    else:
        catalog.upsert_paper(tmp_path, fresh)
    with sqlite3.connect(catalog.catalog_path(tmp_path)) as db:
        rows = db.execute("SELECT doi, metadata_json, pdf_path FROM papers").fetchall()
    assert {key: (json.loads(meta), path) for key, meta, path in rows} == {
        doi: (fresh, ""), catalog.catalog_key(old): (old, "preprint.pdf")}


@pytest.mark.asyncio
async def test_replaced_pdf_is_not_reused_on_followup(storage, monkeypatch):
    from nodes.literature.tests.test_public_reading import pdf_bytes

    def obtain(identifier, dest):
        path = Path(dest) / "cached.pdf"
        path.write_bytes(pdf_bytes("Wetting fronts", "arXiv:" + identifier))
        return str(path)

    monkeypatch.setattr(fetch, "fetch_arxiv_pdf", obtain)
    batch = json.dumps([paper()])
    out = await archive._archive_papers(storage, batch, "test")
    row, = reading._manifest(storage, out["artifact_id"])["papers"]
    path = Path(row["pdf_path"])
    path.write_bytes(pdf_bytes("Something else", "arXiv:2501.90099"))
    with pytest.raises(ValueError, match="digest"):
        reading._pdf_path(row)
    monkeypatch.setattr(fetch, "fetch_arxiv_pdf", lambda *a: str(path))
    retry = await archive._archive_papers(storage, batch, "test")
    assert retry["downloaded_count"] == 0 and retry["paper_count"] == 1
    assert retry["reading"][0]["state"] == "metadata_only"



@pytest.mark.parametrize("published", [False, True])
def test_preprint_versions_have_separate_asset_keys(storage, tmp_path, published):
    import sqlite3
    from nodes.literature.tools import literature_catalog as catalog, paper_images

    old, new = paper("2501.90001v1"), paper("2501.90001v2", doi="10.48550/arXiv.2501.90001")
    if published:
        old["doi"] = new["doi"] = "10.1000/published"
    catalog.upsert_paper(tmp_path, old)
    catalog.upsert_papers(tmp_path, [new, old])
    with sqlite3.connect(catalog.catalog_path(tmp_path)) as db:
        if published:
            assert [json.loads(row[0])["doi"] for row in db.execute("SELECT metadata_json FROM papers")] == [
                "10.1000/published", "10.1000/published"]
        assert [r[0] for r in db.execute("SELECT doi FROM papers ORDER BY doi")] == [
            "10.48550/arxiv.2501.90001v1", "10.48550/arxiv.2501.90001v2"]
    assert paper_images._arxiv_id(new) == new["arxiv_id"]
    assert paper_images._arxiv_id(old) == old["arxiv_id"]



@pytest.mark.asyncio
async def test_arxiv_search_roundtrip_records_observed_version_and_verified_cache(storage, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from nodes.literature.tests.test_public_reading import pdf_bytes
    from shared.tools import papers as tools

    xml = ('<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Wetting fronts</title>'
           '<id>http://arxiv.org/abs/2501.90001</id></entry></feed>')
    monkeypatch.setattr(tools, "_http_get_with_retry", AsyncMock(return_value=SimpleNamespace(text=xml)))
    monkeypatch.setattr(tools, "_arxiv_throttle", AsyncMock())
    tools._cache_reset()
    found = await tools._arxiv_search(storage, "Wetting fronts")
    tools._cache_reset()
    row = dict(found["papers"][0], source=found["source"])
    body = pdf_bytes("Wetting fronts", "arXiv:2501.90001v3") + b" " * 5100
    urls = []

    def respond(client, url):
        urls.append(url)
        return SimpleNamespace(status_code=200, content=body)

    monkeypatch.setattr(fetch.httpx.Client, "get", respond)
    for name, origin in [("first", "arxiv"), ("second", "cache")]:
        out = await archive._archive_papers(storage, json.dumps([row]), name)
        saved, = reading._manifest(storage, out["artifact_id"])["papers"]
        assert saved["fulltext_source"] == origin
        assert saved["arxiv_id"] == "2501.90001"
        assert saved["verified_arxiv_id"] == "2501.90001v3"
        assert out["reading"][0]["verified_arxiv_id"] == saved["verified_arxiv_id"]
    assert urls == ["https://arxiv.org/pdf/2501.90001.pdf"]



def test_revised_title_and_url_only_identifier_survive_page_merge(tmp_path):
    title_only = {"title": "Wetting fronts", "year": 2025}
    link = dict(title_only, url="https://arxiv.org/abs/2501.90001v2")
    new = paper("2501.90001v2", title="Updated wetting fronts")
    result = academic_tool.first_page(State.new("literature", tmp_path), "q", [title_only, link, new], {}, 4)
    row, = result["papers"]
    assert row["title"] == "Wetting fronts"
    assert row["title_aliases"] == ["Updated wetting fronts"]
    assert row["arxiv_id"] == "2501.90001v2"


def test_archive_classification_never_links_a_different_preprint_by_title():
    a, b = paper("2501.90001v1"), paper("2501.90001v2")
    classification = {"clusters": [{"papers": [a, b]}]}
    assert archive._reconcile_classification(classification, [a])["clusters"][0]["papers"] == [a]


def test_bare_preprint_cannot_inherit_a_quote_from_another_observed_version():
    from nodes.literature.tools.finalize_evidence_package import _reading_match

    source = paper(verified_arxiv_id="2501.90001v1")
    index = PublicationIdentityIndex()
    index.remember(source)
    assert _reading_match(paper("2501.90001v2"), index, [source]) is None
    assert _reading_match(paper("2501.90001v1"), index, [source]) is source


@pytest.mark.parametrize("order", ["journal-first", "arxiv-first", "batch", "legacy"])
def test_version_key_resolves_both_standalone_and_published_metadata(tmp_path, order):
    """Metadata for a journal article must not erase an explicit arXiv-only result."""
    import sqlite3
    from nodes.literature.tools import literature_catalog as catalog

    published = paper("2501.90001v2", doi="10.1000/published", pdf_path="linked.pdf")
    standalone = paper("2501.90001v2", pdf_path="standalone.pdf")
    journal = {"doi": published["doi"], "title": published["title"], "pdf_path": "journal.pdf"}
    if order == "batch":
        catalog.upsert_papers(tmp_path, [published, standalone])
    else:
        if order == "arxiv-first":
            catalog.upsert_paper(tmp_path, standalone)
        catalog.upsert_paper(tmp_path, published)
        if order == "legacy":
            with sqlite3.connect(catalog.catalog_path(tmp_path)) as db:
                db.execute("UPDATE papers SET doi=?", (journal["doi"],))
        if order != "arxiv-first":
            catalog.upsert_paper(tmp_path, standalone)
    catalog.upsert_paper(tmp_path, journal)
    for attempt in range(2):
        with sqlite3.connect(catalog.catalog_path(tmp_path)) as db:
            rows = db.execute("SELECT doi, metadata_json, pdf_path FROM papers").fetchall()
        assert {key: (json.loads(meta), path) for key, meta, path in rows} == {
            catalog.content_key(item): (item, item["pdf_path"]) for item in (published, standalone, journal)}
        catalog.upsert_papers(tmp_path, [standalone, published, journal])


def test_reimported_legacy_alias_cannot_overwrite_the_canonical_asset(tmp_path):
    import sqlite3
    from nodes.literature.tools import literature_catalog as catalog

    linked = paper(doi="10.1000/published", pdf_path="current.pdf")
    catalog.upsert_paper(tmp_path, linked)
    with sqlite3.connect(catalog.catalog_path(tmp_path)) as db:
        old = dict(linked, pdf_path="previous.pdf")
        db.execute("INSERT INTO papers(doi, article_dir, index_path, metadata_json, pdf_path, updated_at) "
                   "VALUES(?, '', '', ?, ?, 1)", (linked["doi"], json.dumps(old), old["pdf_path"]))
    catalog.upsert_papers(tmp_path, [{"title": "Journal edition", "doi": linked["doi"]}])
    with sqlite3.connect(catalog.catalog_path(tmp_path)) as db:
        paths = dict(db.execute("SELECT doi, pdf_path FROM papers"))
    assert paths == {catalog.content_key(linked): "current.pdf", linked["doi"]: ""}
