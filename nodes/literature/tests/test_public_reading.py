import json
from pathlib import Path
from types import SimpleNamespace

import fitz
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
    monkeypatch.setattr(public_copy, "fetch_public", lambda url: (url, urls[url]))
    monkeypatch.setattr(scihub_fetcher, "fetch_full_text_via_unpaywall", lambda *a: {"oa_check": "not_oa"})
    paper = SimpleNamespace(title=title, doi=doi, public_sources=list(urls)[:2])
    result = scihub_fetcher.get_full_text(paper, str(tmp_path))
    assert bool(result.get("pdf_path")) == match
    attempts = result["public_copy_attempts"]
    assert [a["url"] for a in attempts] == list(urls)
    assert attempts[0]["outcome"] == "verification_page"
    assert attempts[-1]["outcome"] == ("identity_matched" if match else "doi_not_confirmed_on_first_page")


def test_missing_author_copy_still_uses_independent_oa_pdf(tmp_path, monkeypatch):
    title, doi = "Independent author copy", "10.1234/example"
    pdf = tmp_path / "repository.pdf"
    pdf.write_bytes(pdf_bytes(title, doi))
    monkeypatch.setattr(public_copy, "fetch_public", lambda url: (url, b"No matching publication"))
    monkeypatch.setattr(scihub_fetcher, "fetch_full_text_via_unpaywall",
                        lambda *args: {"pdf_path": str(pdf), "text": "x" * 600, "source": "unpaywall"})
    paper = SimpleNamespace(title=title, doi=doi, pdf_url="https://author.test/missing.pdf")
    result = scihub_fetcher.get_full_text(paper, str(tmp_path))
    assert result["source"] == "unpaywall"
    assert result["public_copy_attempts"][0]["outcome"] == "no_matching_copy"
    assert title in result["text"]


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
    assert "PDF 第 2 页" in state.read_artifact(result["report"])["content"]
    assert all(c["page_text_sha256"] for p in out[:3] for c in p["claim_checks"])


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
    monkeypatch.setattr(public_copy, "fetch_public", lambda url: (url, documents[url]))
    monkeypatch.setattr(scihub_fetcher, "paper_cache_dir", lambda output_dir=None: output_dir or str(tmp_path))
    monkeypatch.setattr(archive_papers, "paper_cache_dir", lambda: str(tmp_path))
    monkeypatch.setattr(archive_papers, "_restore_original_metadata", lambda record: False)
    monkeypatch.setattr(archive_papers, "fetch_paper_image_url", lambda *args: {"status": "unavailable"})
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
    assert matched["claim_checks"][0]["page_text_sha256"] == page["page_text_sha256"]
    assert "claim_checks" not in unmatched and "reading_state" not in unmatched
    assert len(bundle["unknowns"]) == 3
