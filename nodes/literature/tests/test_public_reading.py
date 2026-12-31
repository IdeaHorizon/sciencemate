import json
from pathlib import Path
from types import SimpleNamespace

import fitz
import httpx
import pytest

from core.state import State
from nodes.literature.tools import public_copy, reading, scihub_fetcher
from nodes.literature.tools.archive_papers import _article_dir_name


def pdf_bytes(title, doi):
    with fitz.open() as pdf:
        pdf.new_page().insert_text((50, 50), title + "\n" + doi)
        page = pdf.new_page()
        page.insert_text((50, 50), "\n".join(["Approach and measured variables are described below."] * 10 + [
            "Table 5. Sensitivity: 10%, 20%, 30%, 40%, 50%, 60%, 70%.",
            "Main experiment: 50%.", "Five subsets, each with two people to forget.",
            "Figure 5. Comparison of model variants."]))
        page.insert_text((330, 50), "Adjacent column should not interrupt the first column.")
        return pdf.tobytes()


@pytest.mark.parametrize("match", [True, False])
def test_public_author_copy_checks_identity_and_avoids_challenge(tmp_path, monkeypatch, match):
    title, doi = "Candidate title", "10.1234/example"
    urls = {"https://publisher.test/article": b"Performing security verification",
            "https://author.test/home": b"<li>Other article <a href='/bad.pdf'>PDF</a></li>"
                                       b"<li>Candidate title <a href='/actual.pdf'>PDF</a></li>",
            "https://author.test/actual.pdf": pdf_bytes(title, doi if match else "10.1234/another")}
    monkeypatch.setattr(public_copy, "fetch_public", lambda url, **kw: (url, urls[url]))
    monkeypatch.setattr(scihub_fetcher, "fetch_full_text_via_unpaywall", lambda *a: {"oa_check": "not_oa"})
    paper = SimpleNamespace(title=title, doi=doi, public_sources=list(urls)[:2])
    result = scihub_fetcher.get_full_text(paper, str(tmp_path))
    assert bool(result.get("pdf_path")) == match
    attempts = result["public_copy_attempts"]
    assert [a["url"] for a in attempts] == list(urls)
    assert attempts[0]["outcome"] == "verification_page"
    assert attempts[-1]["outcome"] == ("identity_matched" if match else "doi_not_confirmed_on_first_page")


def test_index_only_preserves_the_source_abstract_without_claiming_a_pdf(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_ENABLE_SCIHUB", "0")
    monkeypatch.setenv("HARNESS_ENABLE_PUBLISHER_FETCH", "0")
    monkeypatch.setattr(scihub_fetcher, "fetch_full_text_via_unpaywall", lambda *a: {})
    monkeypatch.setattr(scihub_fetcher, "fetch_pdf_via_browser", lambda *a, **kw: "")
    abstract = "Repeated sampling in the field. " * 80 + "Only one site differed."
    paper = SimpleNamespace(title="Field sampling", doi="10.1234/missing-pdf", abstract=abstract, is_oa=True)
    result = scihub_fetcher.get_full_text(paper, str(tmp_path))
    assert result["source"] == "index"
    path = Path(result["pdf_path"])
    assert path.suffix == ".json"
    metadata = json.loads(path.read_text(encoding="utf-8"))
    assert metadata["status"] == "仅索引"
    assert metadata["abstract"] == result["text"] == abstract


def test_standard_copy_skips_author_page_and_direct_link(tmp_path, monkeypatch):
    title, doi = "Independent author copy", "10.1234/example"
    pdf = tmp_path / "repository.pdf"
    pdf.write_bytes(pdf_bytes(title, doi))
    def unexpected(*args, **kwargs):
        pytest.fail("A usable standard copy should end the search")
    monkeypatch.setattr(public_copy, "fetch_public", unexpected)
    monkeypatch.setattr(scihub_fetcher, "fetch_full_text_via_unpaywall",
                        lambda *args: {"pdf_path": str(pdf), "text": "x" * 600, "source": "unpaywall"})
    paper = SimpleNamespace(title=title, doi=doi, public_sources=["https://author.test/works"],
                            pdf_url="https://author.test/missing.pdf")
    result = scihub_fetcher.get_full_text(paper, str(tmp_path))
    assert result["source"] == "unpaywall"
    assert result["attempted_strategies"] == ["unpaywall"]
    assert not result.get("public_copy_attempts")
    assert title in result["text"]


@pytest.mark.parametrize("extra", [{}, {"url": "https://journal.test/article"},
                                   {"public_sources": ["https://author.test/preprint"]},
                                   {"url": "https://journal.test/article", "pdf_url": "https://journal.test/p.pdf"}])
@pytest.mark.parametrize("match", [False, True])
def test_ordinary_pdf_checked_regardless_of_alternate_links(tmp_path, monkeypatch, extra, match):
    target = "Wetting of small tubes"
    path = tmp_path / "paper.pdf"
    path.write_bytes(pdf_bytes(target if match else "Unrelated result", ""))
    monkeypatch.setattr(scihub_fetcher, "_standard_full_text", lambda *a: {
        "pdf_path": str(path), "source": "arxiv", "text": "unverified"})
    attempts = []
    def unavailable(url, **kwargs):
        attempts.append(url)
        return url, b"No document"
    monkeypatch.setattr(public_copy, "fetch_public", unavailable)
    result = scihub_fetcher.get_full_text(SimpleNamespace(title=target, **extra), str(tmp_path))
    if match:
        assert target in result["text"] and not attempts
    else:
        assert not result["text"] and not result["pdf_path"]
        assert result["failure_reasons"]["arxiv"] == "title_mismatch"
        assert bool(attempts) == bool(extra.get("public_sources") or extra.get("pdf_url"))


@pytest.mark.parametrize("identifier", ["", "10.1234/another"])
def test_unpaywall_record_can_confirm_omitted_but_not_conflicting_doi(tmp_path, monkeypatch, identifier):
    title, doi = "Independent study", "10.1234/primary"
    link = "https://proceedings.test/example.pdf"
    author = "https://author.test/"
    calls = []
    data = pdf_bytes(title, identifier)
    # The ordinary downloader ignores tiny files.
    data += b" " * max(0, 5001 - len(data))

    def send(request):
        calls.append(request.url.host)
        if request.url.host == "api.unpaywall.org":
            return httpx.Response(200, json={"is_oa": True, "doi": doi, "title": title,
                                             "best_oa_location": {"url_for_pdf": link}})
        return httpx.Response(200, content=data)

    def fallback(url, **kwargs):
        calls.append(url)
        return url, b"No matching document"

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(send)))
    monkeypatch.setattr(scihub_fetcher, "UNPAYWALL_EMAIL", "contact@example.test")
    monkeypatch.setattr(public_copy, "fetch_public", fallback)
    result = scihub_fetcher.get_full_text(SimpleNamespace(title=title, doi=doi, public_sources=[author]),
                                          str(tmp_path))
    if identifier:
        assert not result["pdf_path"]
        assert calls[-1] == author
        assert not result.get("doi_source")
    else:
        assert calls == ["api.unpaywall.org", "proceedings.test"]
        assert result["source"] == "unpaywall"
        assert result["fulltext_url"] == link
        assert result["doi_source"] == "https://api.unpaywall.org/v2/" + doi


@pytest.mark.parametrize("oa_check", ["not_oa", "unknown"])
def test_author_lead_only_after_standard_sources_fail(tmp_path, monkeypatch, oa_check):
    calls = []
    title, doi = "Evidence with a public copy", "10.1234/one"

    def lookup(*args):
        calls.append("unpaywall")
        return {"oa_check": oa_check}

    def fetch(url, **kwargs):
        calls.append(url)
        if url.endswith("/works"):
            return url, b'<li>Evidence with a public copy <a href="/p.pdf">PDF</a></li>'
        return url, pdf_bytes(title, doi)

    monkeypatch.setattr(scihub_fetcher, "fetch_full_text_via_unpaywall", lookup)
    monkeypatch.setattr(public_copy, "fetch_public", fetch)
    paper = SimpleNamespace(title=title, doi=doi, public_sources=["https://author.test/works"])
    result = scihub_fetcher.get_full_text(paper, str(tmp_path))
    assert calls == ["unpaywall", "https://author.test/works", "https://author.test/p.pdf"]
    assert result["source"] == "public_copy"
    assert result["attempted_strategies"] == ["unpaywall", "public_copy"]
    assert result["public_copy_attempts"][-1]["outcome"] == "identity_matched"


def test_known_pdf_precedes_homepage_even_when_pasted_last(tmp_path, monkeypatch):
    title, doi = "Known copy", "10.1234/known"
    pdf = "https://repository.test/article.pdf?download=1"
    paper = SimpleNamespace(title=title, doi=doi, public_sources=["https://author.test/", pdf])
    calls = []

    def fetch(url, **kw):
        calls.append(url)
        return url, pdf_bytes(title, doi)

    monkeypatch.setattr(scihub_fetcher, "fetch_full_text_via_unpaywall", lambda *a: {"oa_check": "not_oa"})
    monkeypatch.setattr(public_copy, "fetch_public", fetch)
    result = scihub_fetcher.get_full_text(paper, str(tmp_path))
    assert calls == [pdf]
    assert result["fulltext_url"] == "https://repository.test/article.pdf"


@pytest.mark.parametrize("pdf_first", [True, False])
def test_article_metadata_can_confirm_doi_missing_from_pdf(tmp_path, monkeypatch, pdf_first):
    title, doi = "A conference paper", "10.1234/paper"
    landing, pdf = "https://proceedings.test/p/", "https://proceedings.test/p.pdf"
    documents = {landing: b'''<html><head>
        <meta name="citation_title" content="A conference paper">
        <meta name="citation_doi" content="10.1234/paper">
        <meta name="citation_pdf_url" content="/p.pdf"></head></html>''',
        pdf: pdf_bytes(title, "")}
    calls = []

    def fetch(url, **kwargs):
        calls.append(url)
        return url, documents[url]

    monkeypatch.setattr(public_copy, "fetch_public", fetch)
    paper = SimpleNamespace(title=title, doi=doi)
    urls = [pdf, landing] if pdf_first else [landing]
    result = public_copy.find_public_copy(paper, urls, str(tmp_path))
    assert result["fulltext_url"] == pdf and result["doi_source"] == landing
    assert calls.count(pdf) == 1
    documents[pdf] = pdf_bytes(title, "10.1234/another")
    assert not public_copy.find_public_copy(paper, urls, str(tmp_path)).get("pdf_path")
    documents[pdf] = pdf_bytes(title, "")
    documents[landing] = documents[landing].replace(b"10.1234/paper", b"10.1234/different")
    assert not public_copy.find_public_copy(paper, urls, str(tmp_path)).get("pdf_path")


@pytest.mark.asyncio
async def test_followup_uses_known_doi_and_does_not_repeat_regular_lookup(tmp_path, monkeypatch):
    from nodes.literature.tools import archive_papers as archive

    state = State.new("literature", tmp_path / "runs")
    title, doi = "Public followup", "10.1234/known"
    monkeypatch.setattr(archive, "paper_cache_dir", lambda: str(tmp_path))
    monkeypatch.setattr(archive, "_restore_original_metadata", lambda record: False)
    monkeypatch.setattr(archive, "fetch_paper_image_url", lambda *args, **kw: {"status": "unavailable"})
    monkeypatch.setattr(archive, "extract_paper_image", lambda *a, **kw: {"status": "not_requested"})
    calls = []

    def lookup(*args):
        calls.append("standard")
        return {"oa_check": "not_oa"}

    def fetch(url, **kwargs):
        calls.append(url)
        return url, pdf_bytes(title, "10.1234/wrong" if "bad" in url else doi)

    monkeypatch.setattr(scihub_fetcher, "fetch_full_text_via_unpaywall", lookup)
    monkeypatch.setattr(public_copy, "fetch_public", fetch)
    paper = {"title": title, "year": 2026}
    first = await archive._archive_papers(state, json.dumps([dict(paper, doi=doi)]), "check")
    assert not first["downloaded_count"] and calls == ["standard"]
    assert first["reading"][0]["standard_attempts"] == [
        {"source": "unpaywall", "outcome": "unpaywall_reports_not_oa"}]
    for copy, count in [("bad", 0), ("good", 1), ("good", 1)]:
        follow = {"title": title, "public_sources": [f"https://author.test/{copy}.pdf?key=temporary"]}
        result = await archive._archive_papers(state, json.dumps([follow]), "check")
        assert result["paper_count"] == 1 and result["downloaded_count"] == count
    assert calls == ["standard", "https://author.test/bad.pdf?key=temporary",
                     "https://author.test/good.pdf?key=temporary"]
    saved = reading._manifest(state, first["artifact_id"])["papers"][0]
    assert saved["doi"] == doi and _article_dir_name(saved) in saved["pdf_path"]
    assert "fulltext_reason" not in saved
    assert "temporary" not in json.dumps(saved)
    assert [a["outcome"] for a in saved["public_copy_attempts"]] == [
        "doi_not_confirmed_on_first_page", "identity_matched"]
    # Another run has a separate survey but shares the verified local PDF.
    fresh = State.new("literature", tmp_path / "other")
    new = await archive._archive_papers(fresh, json.dumps([dict(paper, doi=doi)]), "check")
    assert new["downloaded_count"] == 1
    assert len(calls) == 3
    Path(saved["pdf_path"]).write_bytes(pdf_bytes("Other article", "10.1234/wrong"))
    changed = await archive._archive_papers(fresh, json.dumps([dict(paper, doi=doi)]), "next")
    assert changed["downloaded_count"] == 0 and calls[-1] == "standard"


@pytest.mark.asyncio
async def test_reusing_an_unrelated_index_does_not_overwrite_it(tmp_path, monkeypatch):
    from nodes.literature.tools import archive_papers as archive

    state = State.new("literature", tmp_path / "runs")
    monkeypatch.setattr(archive, "paper_cache_dir", lambda: str(tmp_path))
    index = state.save_artifact(artifact_type="literature_index", name="survey", content="Original bibliography")
    result = await archive._archive_papers(state, "[]", "survey")
    assert result["status"] == "error"
    assert state.read_artifact(index["id"])["content"] == "Original bibliography"


@pytest.mark.asyncio
async def test_original_pages_rechecked_for_index_report_and_downstream(tmp_path, monkeypatch):
    monkeypatch.setattr(scihub_fetcher, "paper_cache_dir", lambda: str(tmp_path))
    state = State.new("literature", tmp_path / "runs")
    papers = []
    for name in ("D-Pruner", "WPU", "Michaud"):
        p = {"title": name, "doi": "10.1234/" + name.lower(), "fulltext_status": "downloaded"}
        path = tmp_path / _article_dir_name(p) / "paper" / "paper.pdf"
        path.parent.mkdir(parents=True)
        path.write_bytes(pdf_bytes(name, p["doi"]))
        p["pdf_path"] = str(path)
        papers.append(p)
    papers.extend([{"title": "Snippet", "snippet": "some text"}, {"title": "Abstract",
        "abstract": "Complete source abstract.", "abstract_source": "pubmed", "abstract_provenance": "source_cache"}])
    raw = state.save_artifact(artifact_type="literature_index", name="original",
                              content=json.dumps({"papers": papers}))
    opened = await reading.read_page(state, raw["id"], 0, 2)
    assert opened["content"].index("Table 5") < opened["content"].index("Adjacent column")
    checks = [
        dict(paper_index=0,page=2,location="Table 5",scope="partial_table",question="Only 50%?",quote="Main experiment: 50%."),
        dict(paper_index=0,page=2,location="Table 5",scope="complete_table",question="Sensitivity levels?",
             quote="Sensitivity: 10%, 20%, 30%, 40%, 50%, 60%, 70%.",variable_range="10%, 20%, 30%, 40%, 50%, 60%, 70%"),
        dict(paper_index=1,page=2,location="Section 6",scope="passage",question="How many random seeds?",
             quote="Five subsets, each with two people to forget.",repeat_unit="five random seeds"),
        dict(paper_index=1,page=2,location="Section 6",scope="passage",question="Replication unit?",
             quote="Five subsets, each with two people to forget.",repeat_unit="two people to forget"),
        dict(paper_index=2,page=2,location="Fig. 5",scope="caption_only",question="Number of curves?",
             quote="Figure 5. Comparison of model variants."),
    ]
    result = await reading.save_reading(state, raw["id"], "panel", checks)
    out = json.loads(state.read_artifact(result["reading_index"])["content"])["papers"]
    assert [p["reading_state"] for p in out] == ["claim_evidence_located", "claim_evidence_located",
                                                  "full_text_obtained", "snippet", "source_abstract"]
    assert len(result["unresolved"]) == 3
    report = state.read_artifact(result["report"])["content"]
    assert "PDF 第 2 页" in report and "five random seeds" not in report
    incorrect = out[1]["claim_checks"][0]
    assert incorrect["passage_located"] and incorrect["status"] == "unknown"
    assert incorrect["unverified_fields"] == ["repeat_unit"]
    assert all(c["page_text_sha256"] for p in out[:3] for c in p["claim_checks"])


@pytest.mark.asyncio
async def test_located_quote_not_lost_to_optional_placeholders_or_title_spacing(tmp_path, monkeypatch):
    from nodes.literature.tools import finalize_evidence_package as package

    monkeypatch.setattr(scihub_fetcher, "paper_cache_dir", lambda: str(tmp_path))
    state = State.new("literature", tmp_path / "runs")
    article = {"title": "Example : Pruning", "year": 2025, "url": "http://arxiv.org/abs/2505.00123v3",
               "fulltext_status": "downloaded"}
    path = tmp_path / _article_dir_name(article) / "paper" / "paper.pdf"
    path.parent.mkdir(parents=True)
    path.write_bytes(pdf_bytes(article["title"], ""))
    article["pdf_path"] = str(path)
    raw = state.save_artifact(artifact_type="literature_index", name="paper",
                              content=json.dumps({"papers": [article]}))
    note = dict(paper_index=0, question="Main setting?", page=2, scope="passage", location="Section 2",
                quote="Main experiment: 50%.", repeat_unit="n/a", variable_range="N/A", unknown="无")
    saved = await reading.save_reading(state, raw["id"], "paper", [note, dict(
        note, question="Any other settings?", unknown="Not established by this line.")])
    assert len(saved["unresolved"]) == 1
    target = {"title": "Example: Pruning", "url": "https://arxiv.org/abs/2505.00123"}
    other = dict(target, url="https://arxiv.org/abs/2505.00999")
    bundle = await package._finalize_evidence_package(state, "result", ["test"], [target, other],
                                                      "Main experiment", reading_index_id=saved["reading_index"])
    result = json.loads(state.read_artifact(bundle["artifact_id"])["content"])
    first, second = result["included_papers"]
    assert first["claim_checks"][0]["status"] == "quote_located"
    assert first["claim_checks"][1]["passage_located"] is True
    assert first["claim_checks"][1]["status"] == "unknown"
    assert "claim_checks" not in second


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["caption_only", "partial_table"])
async def test_main_setting_cannot_rule_out_other_conditions_in_unread_tables(tmp_path, monkeypatch, scope):
    from nodes.literature.tools import finalize_evidence_package as package

    async def metadata(client, doi):
        return {"title": ["Sensitivity"], "DOI": doi}

    monkeypatch.setattr(package, "_fetch_crossref_record", metadata)
    monkeypatch.setattr(scihub_fetcher, "paper_cache_dir", lambda: str(tmp_path))
    state = State.new("literature", tmp_path / "runs")
    paper = {"title": "Sensitivity", "doi": "10.1234/sensitivity", "fulltext_status": "downloaded"}
    path = tmp_path / _article_dir_name(paper) / "paper" / "paper.pdf"
    path.parent.mkdir(parents=True)
    path.write_bytes(pdf_bytes(paper["title"], paper["doi"]))
    paper["pdf_path"] = str(path)
    idx = state.save_artifact(artifact_type="literature_index", name="range",
                              content=json.dumps({"papers": [paper]}))["id"]
    main = dict(paper_index=0, question="Which rates did they test?", page=2, scope=scope,
                location="Main experiment", quote="Main experiment: 50%.", unknown="未测超过 50% 的情形。")
    saved = await reading.save_reading(state, idx, "range", [main])
    out = await package._finalize_evidence_package(state, "audit", ["rates"], [paper], "Main settings",
                                                   reading_index_id=idx)
    assert len(saved["unresolved"]) == 1 and "待核对" in saved["unresolved"][0]["reason"]
    assert "未测超过" not in str(saved)
    for artifact in [idx, saved["report"], out["artifact_id"]]:
        doc = state.read_artifact(artifact)["content"]
        assert "未测超过" not in doc and "Which rates" in doc and "Main experiment: 50%" in doc

    ranges = "10%, 20%, 30%, 40%, 50%, 60%, 70%"
    later = dict(main, scope="complete_table", location="Table 5", quote="Sensitivity: " + ranges,
                 variable_range=ranges, unknown="")
    finished = await reading.save_reading(state, idx, "range", [later])
    assert not finished["unresolved"]
    updated = json.loads(state.read_artifact(out["artifact_id"])["content"])
    check, = updated["included_papers"][0]["claim_checks"]
    assert check["status"] == "quote_located" and check["variable_range"] == ranges


@pytest.mark.asyncio
async def test_unverified_notes_are_not_evidence_about_an_entire_paper(tmp_path, monkeypatch):
    from nodes.literature.tools import finalize_evidence_package as package

    monkeypatch.setattr(scihub_fetcher, "paper_cache_dir", lambda: str(tmp_path))
    state = State.new("literature", tmp_path / "runs")
    paper = {"title": "Sensitivity", "url": "https://paper.test/settings", "fulltext_status": "downloaded"}
    path = tmp_path / _article_dir_name(paper) / "paper" / "paper.pdf"
    path.parent.mkdir(parents=True)
    path.write_bytes(pdf_bytes(paper["title"], ""))
    paper["pdf_path"] = str(path)
    index = state.save_artifact(artifact_type="literature_index", name="gaps",
                                content=json.dumps({"papers": [paper]}))["id"]
    checked = dict(paper_index=0, page=2, scope="passage", location="Main experiment",
                   question="What is the default?", quote="Main experiment: 50%.")
    notes = [
        dict(paper_index=0, question="有对照吗？", unknown="全文未设置对照，其他研究也未直接测。"),
        dict(paper_index=0, question="What is the gain?", unknown="Performance increased by 38%."),
        dict(paper_index=0, question="How large?", unknown="提升38个百分点尚待核实。"),
        dict(checked, question="Which other rates?", unknown="The entire study only used 50%."),
        dict(paper_index=0, question="What about seeds?", unknown="随机种子尚待核实。"),
    ]
    saved = await reading.save_reading(state, index, "gaps", [checked, *notes])
    out = await package._finalize_evidence_package(state, "test", ["rates"], [paper], "Defaults",
                                                   reading_index_id=index)
    assert len(saved["unresolved"]) == len(notes)
    for artifact in [index, saved["report"], out["artifact_id"]]:
        text = state.read_artifact(artifact)["content"]
        assert all(n["question"] in text for n in notes)
        assert "Main experiment: 50%." in text and "随机种子尚待核实" in text
        assert "未设置对照" not in text and "38%" not in text and "38个" not in text and "entire study" not in text
    again = await reading.save_reading(state, index, "gaps", [])
    assert saved["unresolved"] == again["unresolved"]


def test_table_range_must_contain_each_level_with_numeric_boundaries():
    cells = "10% 5.49 20% 5.52 30% 5.61"
    assert reading._range_supported("10%, 20%, 30%", cells)
    assert not reading._range_supported("5%, 20%, 30%", cells)
    assert not reading._range_supported("10%, 25%, 30%", cells)


def test_numeric_substrings_are_not_evidence():
    assert not reading._range_supported("5%", "15%, 20%")
    assert not reading._range_supported("5%, 20%", "15%, 20%")
    assert not reading._passage_match("2 people", "12 people")
    assert not reading._passage_match("5%", "15%")
    assert reading._range_supported("10%, 20%", "10%, 20%.")


@pytest.mark.asyncio
async def test_author_landing_page_to_evidence_package(tmp_path, monkeypatch):
    from nodes.literature.tools import archive_papers, finalize_evidence_package as package

    state = State.new("literature", tmp_path / "runs")
    title, doi = "Measured variables", "10.1234/table"
    paper = {"title": title, "doi": doi, "public_sources": ["https://author.test/works"]}
    documents = {"https://author.test/works": b"<li>Measured variables <a href='/paper.pdf'>PDF</a></li>",
                 "https://author.test/paper.pdf": pdf_bytes(title, doi)}
    monkeypatch.setattr(public_copy, "fetch_public", lambda url, **kw: (url, documents[url]))
    monkeypatch.setattr(scihub_fetcher, "paper_cache_dir", lambda output_dir=None: output_dir or str(tmp_path))
    monkeypatch.setattr(archive_papers, "paper_cache_dir", lambda: str(tmp_path))
    monkeypatch.setattr(archive_papers, "_restore_original_metadata", lambda record: False)
    monkeypatch.setattr(archive_papers, "fetch_paper_image_url", lambda *args, **kw: {"status": "unavailable"})
    monkeypatch.setattr(archive_papers, "extract_paper_image", lambda *a, **kw: {"status": "not_requested"})

    async def metadata(*_):
        return {"title": [title]}
    monkeypatch.setattr(package, "_fetch_crossref_record", metadata)

    archived = await archive_papers._archive_papers(state, json.dumps([paper]), "original")
    assert archived["reading"][0]["state"] == "full_text_obtained"
    index_id = archived["artifact_id"]
    page = await reading.read_page(state, index_id, 0, 2)
    assert "Table 5" in page["content"]
    note = dict(paper_index=0, page=2, location="Table 5", scope="complete_table",
                question="Levels?", quote="10%, 20%, 30%, 40%, 50%, 60%, 70%.",
                variable_range="10%, 20%, 30%, 40%, 50%, 60%, 70%", page_text_sha256=page["page_text_sha256"])
    saved = await reading.save_reading(state, index_id, "survey", [
        note, dict(note, question="Other level?", variable_range="0%"),
        dict(note, question="Older copy?", page_text_sha256="stale"),
    ])
    # Re-saving an index cannot silently accept a previously mismatched page.
    saved = await reading.save_reading(state, saved["reading_index"], "review", [])
    assert len(saved["unresolved"]) == 2
    other = dict(paper, doi="10.1234/other", reading_state="claim_evidence_located",
                 claim_checks=[{"status": "quote_located"}])
    result = await package._finalize_evidence_package(
        state, "findings", ["variables"], [paper, other], "Table 5", reading_index_id=saved["reading_index"])
    bundle = json.loads(state.read_artifact(result["artifact_id"])["content"])
    matched, unmatched = bundle["included_papers"]
    assert matched["reading_state"] == "claim_evidence_located"
    assert matched["fulltext_url"] == "https://author.test/paper.pdf"
    assert matched["claim_checks"][0]["page_text_sha256"] == page["page_text_sha256"]
    assert "claim_checks" not in unmatched and "reading_state" not in unmatched
    assert len(bundle["unknowns"]) == 3


@pytest.mark.asyncio
async def test_standard_only_failure_reaches_survey_and_handoff(tmp_path):
    from nodes.literature.tools import finalize_evidence_package as package

    state = State.new("literature", tmp_path / "runs")
    paper = {"title": "A missing comparator", "url": "https://paper.test/two"}
    source = dict(paper, fulltext_status="not_oa", fulltext_reason="unpaywall_reports_not_oa",
                  fetch_attempted=["arxiv", "unpaywall"],
                  fetch_failure_reasons={"arxiv": "Timeout at https://archive.test/?key=temporary"})
    index = state.save_artifact(artifact_type="literature_index", name="reading",
                                content=json.dumps({"papers": [source]}))
    saved = await reading.save_reading(state, index["id"], "reading", [])
    report = state.read_artifact(saved["report"])["content"]
    assert "unpaywall_reports_not_oa" in report and "temporary" not in report
    supplied = dict(paper, standard_attempts=[{"source": "arxiv", "outcome": "downloaded"}])
    out = await package._finalize_evidence_package(
        state, "followup", ["test"], [supplied], "Unresolved", reading_index_id=saved["reading_index"])
    content = state.read_artifact(out["artifact_id"])["content"]
    assert "temporary" not in content
    bundle = json.loads(content)
    missing, = bundle["unknowns"]
    assert "全文" in missing["reason"]
    assert missing["standard_attempts"] == bundle["included_papers"][0]["standard_attempts"] == [
        {"source": "arxiv", "outcome": "fetch_failed"},
        {"source": "unpaywall", "outcome": "unpaywall_reports_not_oa"}]


@pytest.mark.asyncio
async def test_failed_public_routes_reach_report_and_handoff(tmp_path, monkeypatch):
    from nodes.literature.tools import finalize_evidence_package as package

    state = State.new("literature", tmp_path / "runs")
    title = "Evidence missing"
    source = {"title": title, "url": "https://paper.test/one", "fulltext_status": "fetch_failed",
              "public_copy_attempts": [{"url": "https://author.test/p?token=temporary", "outcome": "http_403"},
                                       {"url": "https://archive.test/p", "outcome": "title_mismatch"}]}
    raw = state.save_artifact(artifact_type="literature_index", name="evidence",
                              content=json.dumps({"papers": [source]}))
    saved = await reading.save_reading(state, raw["id"], "evidence", [
        {"paper_index": 0, "question": "Which settings?", "unknown": "No accessible comparison."}])
    report = state.read_artifact(saved["report"])["content"]
    assert "http_403" in report and "title_mismatch" in report and "temporary" not in report
    supplied = {"title": title, "url": source["url"], "public_copy_attempts": [{"outcome": "identity_matched"}]}
    out = await package._finalize_evidence_package(state, "case", ["test"], [supplied], "Unresolved",
                                                   reading_index_id=saved["reading_index"])
    content = state.read_artifact(out["artifact_id"])["content"]
    bundle = json.loads(content)
    assert [a["outcome"] for a in bundle["included_papers"][0]["public_copy_attempts"]] == [
        "http_403", "title_mismatch"]
    assert "temporary" not in content and "identity_matched" not in content
    assert any("No accessible comparison" in u["reason"] for u in bundle["unknowns"])
    assert any("全文" in u["reason"] for u in bundle["unknowns"])


@pytest.mark.asyncio
async def test_two_addresses_for_one_url_reach_survey_and_package_in_order(tmp_path):
    from nodes.literature.tools import finalize_evidence_package as package

    state = State.new("literature", tmp_path / "runs")
    paper = {"title": "Two addresses", "url": "https://paper.test/article"}
    routes = [
        {"route": "direct", "address": "8.8.8.8", "outcome": "ConnectTimeout"},
        {"route": "direct", "address": "1.1.1.1", "outcome": "ReadTimeout"},
    ]
    source = dict(paper, fulltext_status="fetch_failed", public_copy_attempts=[{
        "url": "https://paper.test/doc?token=temporary", "outcome": "ReadTimeout",
        "routes": [dict(r, error="private detail") for r in routes],
    }])
    raw = state.save_artifact(artifact_type="literature_index", name="a",
                              content=json.dumps({"papers": [source]}))
    saved = await reading.save_reading(state, raw["id"], "a", [])
    out = await package._finalize_evidence_package(
        state, "a", ["test"], [paper], "Pending", reading_index_id=saved["reading_index"])
    content = state.read_artifact(out["artifact_id"])["content"]
    bundle = json.loads(content)
    report = state.read_artifact(saved["report"])["content"]
    for attempts in (bundle["included_papers"][0]["public_copy_attempts"], bundle["unknowns"][0]["attempts"]):
        attempt, = attempts
        assert attempt.get("routes") == routes
    assert "ConnectTimeout" in report and "ReadTimeout" in report
    assert "temporary" not in report + content and "private detail" not in report + content
    from shared.lib.literature_handoff import unresolved_citations
    downstream = unresolved_citations(state, state.list_artifacts("literature_evidence_package", own_only=True))
    failure = next(item for item in downstream["items"] if "全文" in item["reason"])
    assert failure["reason"].index("ConnectTimeout") < failure["reason"].index("ReadTimeout")
    assert failure["pointer"] == "/unknowns/0"


@pytest.mark.asyncio
async def test_followup_archive_keeps_checked_paper_and_survey(tmp_path, monkeypatch):
    from nodes.literature.tools import archive_papers as archive

    state = State.new("literature", tmp_path / "runs")
    monkeypatch.setattr(archive, "paper_cache_dir", lambda: str(tmp_path))
    monkeypatch.setattr(scihub_fetcher, "paper_cache_dir", lambda: str(tmp_path))
    doi = "10.1234/retained"
    paper = {"title": "Earlier source", "doi": doi}
    pdf = tmp_path / _article_dir_name(paper) / "paper" / "author.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(pdf_bytes(paper["title"], doi))
    def collect(record, *args, **kwargs):
        if record["doi"] == doi:
            return dict(record, fulltext_status="downloaded", pdf_path=str(pdf),
                        reading_state="full_text_obtained")
        return dict(record, fulltext_status="oa_unknown", reading_state="metadata_only")
    monkeypatch.setattr(archive, "_archive_one", collect)
    name = "same-survey"
    first = await archive._archive_papers(state, json.dumps([paper]), name)
    saved = await reading.save_reading(state, first["artifact_id"], name, [{
        "paper_index": 0, "question": "Was the main setting tested?", "page": 2,
        "location": "Main experiment", "quote": "Main experiment: 50%.", "scope": "passage",
    }], synthesis="The main setting has direct support.", screening=[{
        "topic": "Sensitivity", "candidate": "Earlier source", "decision": "include",
        "reason": "Reports the main experiment.", "remaining": "Other settings not reviewed."
    }])
    later = await archive._archive_papers(state, json.dumps([{"title":"New source","doi":"10.1234/new"}]), name)
    assert first["artifact_id"] == later["artifact_id"]
    index = json.loads(state.read_artifact(later["artifact_id"])["content"])
    assert [p["doi"] for p in index["papers"]] == [doi, "10.1234/new"]
    assert index["papers"][0]["claim_checks"][0]["status"] == "quote_located"
    assert "New source" in state.read_artifact(saved["report"])["content"]
    await reading.save_reading(state, later["artifact_id"], name, [])
    report = state.read_artifact(saved["report"])["content"]
    assert "Other settings not reviewed." in report and "main setting has direct support" in report


@pytest.mark.asyncio
async def test_find_passage_returns_page_and_offset_for_readback(tmp_path, monkeypatch):
    monkeypatch.setattr(scihub_fetcher, "paper_cache_dir", lambda: str(tmp_path))
    state = State.new("literature", tmp_path / "runs")
    paper = {"title": "Source", "doi": "10.1234/located", "fulltext_status": "downloaded"}
    path = tmp_path / _article_dir_name(paper) / "paper" / "paper.pdf"
    path.parent.mkdir(parents=True)
    path.write_bytes(pdf_bytes(paper["title"], paper["doi"]))
    paper["pdf_path"] = str(path)
    index = state.save_artifact(artifact_type="literature_index", name="pages",
                                content=json.dumps({"papers":[paper]}))["id"]
    hit = await reading.read_page(state, index, 0, find="two people")
    assert hit["matches"][0]["page"] == 2
    location = hit["matches"][0]
    page = await reading.read_page(state, index, 0, location["page"], offset=location["offset"])
    assert page["content"].startswith("two people")
    assert page["page_text_sha256"] == location["page_text_sha256"]
    saved = await reading.save_reading(state, index, "page-check", [
        {"paper_index": 0, "question": "How many repeats?", "page": 2, "location": "Table 5",
         "scope": "passage", "quote": "two people to forget.", "unknown": "Seed count unreported."}])
    report = state.read_artifact(saved["report"])["content"]
    assert "two people to forget." in report and "Seed count unreported." in report
    assert len(saved["unresolved"]) == 1
    miss = await reading.read_page(state, index, 0, find="random seeds")
    assert miss["matches"] == [] and miss["next_page"] is None


@pytest.mark.parametrize("problem,expected", [
    ("no_title", "missing_target_title"), ("bad_pdf", "invalid_pdf"),
    ("wrong_doi", "doi_not_confirmed_on_first_page"), ("no_parser", "pdf_parser_unavailable"),
])
def test_ordinary_failure_reports_specific_safe_reason(tmp_path, monkeypatch, problem, expected):
    target = "Wetting fronts"
    path = tmp_path / "from-cache.pdf"
    path.write_bytes(b"corrupt" if problem == "bad_pdf" else pdf_bytes(target, "10.1234/other"))
    monkeypatch.setattr(scihub_fetcher, "_standard_full_text", lambda *args: {
        "source": "unpaywall", "pdf_path": str(path), "text": "unverified"})
    if problem == "no_parser":
        import sys
        monkeypatch.setitem(sys.modules, "fitz", None)
    p = SimpleNamespace(title="" if problem == "no_title" else target, doi="10.1234/target")
    result = scihub_fetcher.get_full_text(p, str(tmp_path))
    assert not result["pdf_path"] and not result["text"]
    assert result["failure_reasons"]["unpaywall"] == expected


def test_bad_standard_copy_does_not_hide_a_verified_alternative(tmp_path, monkeypatch):
    target, doi = "Wetting fronts", "10.1234/target"
    bad = tmp_path / "wrong.pdf"
    bad.write_bytes(pdf_bytes("Different title", doi))
    monkeypatch.setattr(scihub_fetcher, "_standard_full_text", lambda *args: {
        "source": "unpaywall", "pdf_path": str(bad), "text": "unverified"})
    monkeypatch.setattr(public_copy, "fetch_public", lambda url, **opts: (url, pdf_bytes(target, doi)))
    p = SimpleNamespace(title=target, doi=doi, public_sources=["https://author.test/ok.pdf"])
    result = scihub_fetcher.get_full_text(p, str(tmp_path))
    assert result["source"] == "public_copy" and Path(result["pdf_path"]) != bad
    assert result["failure_reasons"]["unpaywall"] == "title_mismatch"
    assert target in result["text"] and "Different title" not in result["text"]


def test_same_results_quote_is_locatable_for_incompatible_interpretations(tmp_path, monkeypatch):
    import fitz
    from nodes.literature.tools import reading

    pdf = tmp_path / "S1.pdf"
    text = "Mean time per job (ms). A: baseline 100, method 90. B: baseline 100, method 70."
    with fitz.open() as doc:
        doc.new_page().insert_text((36, 72), text)
        doc.save(pdf)
    monkeypatch.setattr(reading, "_pdf_path", lambda paper: pdf)
    for question in ("A and B saved 10% and 30%?", "A saved 30%?", "Peak memory fell 10%?"):
        observation = reading._check({}, dict(question=question, quote=text, page=1,
                                               scope="passage", location="Results"))
        assert observation["status"] == "quote_located"
        assert observation["question"] == question
