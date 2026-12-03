"""Network facts must survive the real bibliography write/read/render path."""
import asyncio
import json

import httpx
import pytest

from nodes.writing.tests.test_w_rebuild import _pages, _state
from nodes.writing.tools import w_bib
from nodes.writing.tools.w_common import fragment_problems
from nodes.writing.tools.w_render import hard_lines


@pytest.fixture
def network(monkeypatch):
    client = httpx.AsyncClient

    def use(handler, *, registry=False):
        def respond(request):
            # Existing DOI cases exercise content negotiation for other registrars.
            if not registry and request.url.host == "api.crossref.org":
                return httpx.Response(404)
            return handler(request)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(
            **kw, transport=httpx.MockTransport(respond)))
    return use


def test_http500_is_unknown_and_draft_is_preserved(tmp_path, network):
    st = _state(tmp_path)
    from nodes.writing.tools.w_brief import load_brief
    from nodes.writing.tools.w_common import write_yaml
    brief = load_brief(st)
    brief["genre"] = "sci_article_en"  # no unrelated legacy 20-reference count requirement
    write_yaml(st, st.workspace_root / "brief.yaml", brief)
    network(lambda req: httpx.Response(500))
    result = asyncio.run(w_bib._write_bibliography(st,
        '@misc{outage, title={Service report}, url={https://example.org/report}}'))
    assert result["status"] == "success_with_issues"
    assert result["unchecked"] == ["outage"] and result["bad"] == []
    restored = asyncio.run(w_bib._read_bibliography(st))
    assert restored["entries"][0]["check"]["status"] == "unavailable"
    mdir = st.workspace_root / "manuscript"
    assert "outage" in (mdir / "refs.bib").read_text()
    (mdir / "sections" / "introduction.tex").write_text(r"\cite{outage}")
    for p in (mdir / "sections").glob("*.tex"):
        if p.stem != "introduction":
            p.unlink()
    h5 = hard_lines(st, _pages(st), "")["H5_bibliography"]
    assert h5["passed"] and h5["unchecked_cited"] == ["outage"]


def test_real_doi_with_wrong_title_is_mismatch(tmp_path, network):
    st = _state(tmp_path)
    network(lambda req: httpx.Response(200, json={
        "DOI": "10.5555/real", "title": "Actual research paper",
        "author": [{"given": "Ada", "family": "Lovelace"}]}))
    result = asyncio.run(w_bib._write_bibliography(st,
        '@article{wrong, title={{Invented} paper}, author={Lovelace, Ada}, doi={10.5555/real}}'))
    assert result["bad"] == ["wrong"]
    assert result["entries"][0]["check"]["status"] == "mismatch"


def test_nested_title_is_not_truncated():
    assert w_bib._fields('title={{ASTRA-SIM}: A simulator}, year={2020}')["title"] == "{ASTRA-SIM}: A simulator"


def test_agent_research_terms_do_not_fail_fragment_or_fixture(tmp_path):
    text = "The orchestrator adapts each artifact in the agent harness. 调度器与审计是研究对象。"
    assert fragment_problems(text) == []
    st = _state(tmp_path)
    pages = _pages(st)
    pages[1] += "\n" + text
    facts = hard_lines(st, pages, "")
    assert all(v["passed"] for k, v in facts.items() if k.startswith("H2"))
    # A concrete unresolved reference remains observable, regardless of vocabulary.
    pages[1] += "\n参见图 ??。"
    assert not hard_lines(st, pages, "")["H3_references_resolved"]["passed"]


@pytest.mark.parametrize("code,expected", [(200, "resolved"), (404, "invalid"), (410, "invalid"),
                                         (401, "unavailable"), (403, "unavailable"),
                                         (429, "unavailable"), (503, "unavailable")])
def test_network_facts_keep_absent_and_unavailable_distinct(network, code, expected):
    from nodes.literature.tools.reference_metadata import resolve_reference
    network(lambda req: httpx.Response(code))
    fact = asyncio.run(resolve_reference("url", "https://example.org/paper", {}))
    assert fact["status"] == expected


def test_timeout_can_be_rechecked_without_losing_draft(tmp_path, network):
    st = _state(tmp_path)
    bib = '@misc{retry, title={A report}, url={https://example.org/paper}}'

    def timeout(req):
        raise httpx.ReadTimeout("offline", request=req)

    network(timeout)
    first = asyncio.run(w_bib._write_bibliography(st, bib))
    assert first["unchecked"] == ["retry"] and first["bad"] == []
    network(lambda req: httpx.Response(200))
    second = asyncio.run(w_bib._write_bibliography(st, bib))
    assert second["status"] == "success" and second["unchecked"] == []


def test_legitimate_nested_title_and_author_initials_match(tmp_path, network):
    st = _state(tmp_path)
    network(lambda req: httpx.Response(200, json={"DOI": "10.5555/real",
        "title": "ASTRA-SIM: A simulator", "author": [{"given": "Ada", "family": "Lovelace"}]}))
    result = asyncio.run(w_bib._write_bibliography(st,
        '@article{valid, title={{ASTRA-SIM}: A simulator}, author={A. Lovelace}, doi={10.5555/real}}'))
    assert result["status"] == "success"
    assert result["entries"][0]["check"]["comparisons"] == {"title": "match", "author": "match"}


def test_author_mismatch_is_not_hidden_by_real_title(tmp_path, network):
    st = _state(tmp_path)
    network(lambda req: httpx.Response(200, json={"title": "A real title",
        "author": [{"given": "Ada", "family": "Lovelace"}]}))
    result = asyncio.run(w_bib._write_bibliography(st,
        '@article{wrong, title={A real title}, author={Other, Person}, doi={10.5555/real}}'))
    assert result["bad"] == ["wrong"]
    assert result["entries"][0]["check"]["comparisons"]["author"] == "mismatch"


def test_legacy_outage_is_derived_from_observation_without_rewriting(tmp_path):
    st = _state(tmp_path)
    mdir = st.workspace_root / "manuscript"
    (mdir / "refs.bib").write_text('@misc{legacy, title={Report}, url={https://example.org}}')
    path = mdir / "bib_check.json"
    old = json.dumps({"entries": [{"key": "legacy", "check": "http 500"}], "bad": [], "duplicates": []})
    path.write_text(old)
    result = asyncio.run(w_bib._read_bibliography(st))
    assert result["unchecked"] == ["legacy"] and result["bad"] == []
    (mdir / "sections" / "introduction.tex").write_text(r"\cite{legacy}")
    assert hard_lines(st, _pages(st), "")["H5_bibliography"]["unchecked_cited"] == ["legacy"]
    assert path.read_text() == old


def test_legacy_resolved_is_not_upgraded_to_metadata_verification():
    old = {"entries": [{"key": "old", "check": "resolved"}]}
    fact = w_bib.bibliography_facts(old)[0]["check"]
    assert fact == {"status": "resolved", "scope": "identifier", "legacy_observation": "resolved"}


@pytest.mark.parametrize("body,expected", [
    ("not XML", "unavailable"),
    ('<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>http://arxiv.org/abs/2401.12345v2</id>'
     '<title>Real paper</title><author><name>Ada Lovelace</name></author></entry></feed>', "resolved"),
])
def test_arxiv_uses_literature_parser(network, body, expected):
    from nodes.literature.tools.reference_metadata import resolve_reference
    network(lambda req: httpx.Response(200, text=body))
    result = asyncio.run(resolve_reference("arxiv", "2401.12345", {"title": "Real paper"}))
    assert result["status"] == expected


@pytest.mark.parametrize("author,canonical", [
    ("A. Lovelace and others", [{"family": "Lovelace"}, {"family": "Babbage"}]),
    ("{The Research and Development Group}", [{"literal": "The Research and Development Group"}]),
])
def test_partial_and_corporate_authors_are_not_rejected(tmp_path, network, author, canonical):
    st = _state(tmp_path)
    network(lambda req: httpx.Response(200, json={"title": "A real title", "author": canonical}))
    result = asyncio.run(w_bib._write_bibliography(st,
        '@article{valid, title={A real title}, author={' + author + '}, doi={10.5555/real}}'))
    assert result["bad"] == []


def test_close_title_variant_is_unknown_not_false_mismatch(tmp_path, network):
    st = _state(tmp_path)
    network(lambda req: httpx.Response(200, json={"title": "A simulator for distributed agent systems"}))
    result = asyncio.run(w_bib._write_bibliography(st,
        '@article{variant, title={A simulator for distributed agent system}, doi={10.5555/real}}'))
    assert result["bad"] == [] and result["unchecked"] == ["variant"]


def test_review_contract_does_not_reintroduce_vocabulary_verdict():
    from pathlib import Path
    spec = (Path(__file__).resolve().parents[1] / "review_spec.md").read_text()
    assert "这类过程话 → major" not in spec


def test_bibliography_without_check_file_remains_unknown(tmp_path):
    st = _state(tmp_path)
    mdir = st.workspace_root / "manuscript"
    (mdir / "bib_check.json").unlink()
    (mdir / "refs.bib").write_text('@misc{imported, title={Imported report}, url={https://example.org}}')
    result = asyncio.run(w_bib._read_bibliography(st))
    assert result["unchecked"] == ["imported"]


def test_malformed_url_does_not_discard_bibliography(tmp_path):
    st = _state(tmp_path)
    result = asyncio.run(w_bib._write_bibliography(st,
        '@misc{invalid, title={Bad URL}, url={http://[invalid}}'))
    assert result["bad"] == ["invalid"]


def test_referee_receives_unknown_facts_not_only_passed_boolean(tmp_path, monkeypatch, network):
    from nodes.writing.tools import w_referee
    from nodes.writing.tests.test_author_delivery import _rendered, _native_reviewer
    st = _state(tmp_path)
    network(lambda req: httpx.Response(500))
    asyncio.run(w_bib._write_bibliography(st,
        '@misc{outage, title={A report}, url={https://example.org/paper}}'))
    _rendered(st)
    seen = _native_reviewer(st, monkeypatch)
    assert asyncio.run(w_referee._referee_review(st))["status"] == "success"
    subject = st.read_artifact(seen[0]["node_inputs"]["artifact_id"])
    facts = subject["metadata"]["bibliography_verification"]
    assert any(f["key"] == "outage" and f["check"]["status"] == "unavailable" for f in facts)


def test_article_url_compares_citation_metadata_on_write_and_read(tmp_path, network):
    st = _state(tmp_path)
    page = ('<html><head><meta name="citation_title" content="Measured seasonal variation">'
            '<meta name="citation_author" content="Nguyen, An"></head></html>')
    network(lambda req: httpx.Response(200, text=page, headers={"content-type": "text/html; charset=UTF-8"}))
    bib = '@article{coast, title={A genealogy of instruments}, author={Lee, Chris}, url={https://example.org/a}}'
    result = asyncio.run(w_bib._write_bibliography(st, bib))
    assert result["bad"] == ["coast"]
    fact = asyncio.run(w_bib._read_bibliography(st))["entries"][0]["check"]
    assert fact["comparisons"] == {"title": "mismatch", "author": "mismatch"}
    assert fact["claim_support"] == "not_assessed"


def test_related_article_in_body_does_not_establish_page_identity(network):
    from nodes.literature.tools.reference_metadata import resolve_reference
    network(lambda req: httpx.Response(200, headers={"content-type": "text/html"},
        text='<html><head></head><body><meta name="citation_title" content="Another article"></body></html>'))
    fact = asyncio.run(resolve_reference("url", "https://example.org/a", {"title": "Another article"}))
    assert fact["scope"] == "identifier" and fact["metadata_comparison"] == "not_performed"


def test_public_given_name_distinguishes_same_surname_different_initials():
    from nodes.literature.tools.reference_metadata import compare_reference_metadata

    metadata = {"title": "A physical measurement", "families": ["Garcia"], "given_names": ["Elena"]}
    def compare(author):
        return compare_reference_metadata({"title": metadata["title"], "author": author}, metadata)["status"]
    assert compare("Garcia, S.") == "mismatch"
    assert compare("Garcia, É.") == "resolved"
    assert compare("Garcia") == "resolved"


def test_publisher_romanization_is_not_reported_as_wrong_authorship():
    from nodes.literature.tools.reference_metadata import compare_reference_metadata

    fields = {"author": "Ostergard, P."}
    assert compare_reference_metadata(fields, {"families": ["Østergård"]})["comparisons"]["author"] == "unavailable"
    assert compare_reference_metadata(fields, {"families": ["Sandberg"]})["comparisons"]["author"] == "mismatch"


@pytest.mark.parametrize(("identifier", "article_id", "expected"), [
    ("2401.00001v2", "2401.00001", "mismatch"),
    ("math.GT/0112345", "math.GT/0112345", "mismatch"),
    ("2401.00001", "2401.00002", "unavailable"),
])
def test_bibliography_uses_only_the_requested_arxiv_article(tmp_path, network, identifier, article_id, expected):
    st = _state(tmp_path)
    requests = []

    def lookup(req):
        requests.append(str(req.url))
        if req.url.host == "export.arxiv.org":
            return httpx.Response(403)
        return httpx.Response(200, text=f'<html><head><meta name="citation_title" content="Primary study">'
            f'<meta name="citation_author" content="Lovelace, Ada"><meta name="citation_arxiv_id" content="{article_id}">'
            '</head><body>Research article</body></html>')

    network(lookup)
    bib = '@misc{study, title={Primary study}, author={Lovelace, B.}, archiveprefix={arXiv}, eprint={' + identifier + '}}'
    saved = asyncio.run(w_bib._write_bibliography(st, bib))
    check = saved["entries"][0]["check"]
    assert check["status"] == expected
    assert requests[0] == "https://arxiv.org/abs/" + identifier
    if expected == "mismatch":
        assert len(requests) == 1 and check["comparisons"]["author"] == "mismatch"
        assert check["claim_support"] == "not_assessed"
    else:
        assert len(requests) == 2 and check["article_lookup"]["http_status"] == 200


def test_arxiv_limited_record_stays_unchecked_without_second_lookup(network):
    from nodes.literature.tools.reference_metadata import resolve_reference
    calls = []
    def rate_limited(req):
        calls.append(str(req.url))
        return httpx.Response(429)
    network(rate_limited)
    found = asyncio.run(resolve_reference("arxiv", "2401.00001", {"title": "An article"}))
    assert found["status"] == "unavailable" and found["http_status"] == 429
    assert calls == ["https://arxiv.org/abs/2401.00001"]


def test_typeset_and_unicode_titles_keep_the_scientific_symbol():
    from nodes.literature.tools.reference_metadata import compare_reference_metadata
    reference = {"title": "Transport in the α phase"}
    def compare(title):
        return compare_reference_metadata({"title": title}, reference)["comparisons"]["title"]
    assert compare(r"Transport in the $\alpha$ phase") == "match"
    assert compare(r"Transport in the $\beta$ phase") != "match"
    first = {"title": r"Study of $\UnpublishedModelA$"}
    assert compare_reference_metadata(first, {"title": r"Study of $\UnpublishedModelB$"})["status"] != "resolved"

def test_registry_detects_deposited_author_mismatch_and_honours_throttling(network):
    from nodes.literature.tools.reference_metadata import resolve_reference
    requests = []
    def publisher(request):
        requests.append(request.url.host)
        assert request.url.host == "api.crossref.org"
        return httpx.Response(200, json={"message": {"DOI": "10.5555/test", "title": ["A result"],
                 "author": [{"family": "Smith", "given": "Jane"}]}})
    network(publisher, registry=True)
    result = asyncio.run(resolve_reference("doi", "10.5555/test", {"title": "A result", "author": "Smith, P."}))
    assert result["comparisons"] == {"title": "match", "author": "mismatch"}
    assert result["claim_support"] == "not_assessed"
    def busy(request):
        requests.append(request.url.host)
        return httpx.Response(429, headers={"Retry-After": "120"})
    network(busy, registry=True)
    result = asyncio.run(resolve_reference("doi", "10.5555/test", {"title": "A result"}))
    assert result["status"] == "unavailable" and result["retry_after"] == "120"
    assert requests == ["api.crossref.org", "api.crossref.org"]


def test_inline_deposit_formatting_preserves_word_boundaries_and_math():
    from nodes.literature.tools.reference_metadata import compare_reference_metadata
    fields = {"title": "Bravyi and 0 < x < 2"}
    assert compare_reference_metadata(fields, {"title": "<scp>B</scp>ravyi and 0 &lt; x &lt; 2"})["status"] == "resolved"
