"""Bibliography observations follow the actual bytes in a bound Project workspace."""
from __future__ import annotations

import asyncio
import hashlib
import json

import pytest

from core import tool_registry
from nodes.writing.tests.test_project_native_review import _bound_author
from nodes.writing.tests.test_w_rebuild import _pages
from nodes.writing.tools import w_bib, w_render
from nodes.writing.tools.w_brief import load_brief
from nodes.writing.tools.w_common import manuscript_dir, write_yaml


BIB = ('@article{reference, title={An actual study}, author={Lovelace, Ada}, '
       'doi={10.5555/example}}')


@pytest.fixture
def author(tmp_path):
    state = _bound_author(tmp_path)
    brief = load_brief(state)
    brief["genre"] = "sci_article_en"
    write_yaml(state, state.workspace_root / "brief.yaml", brief)
    sections = manuscript_dir(state) / "sections"
    for path in sections.glob("*.tex"):
        path.unlink()
    (sections / "introduction.tex").write_text(r"\cite{reference}", encoding="utf-8")
    return state


def _write(state, bibtex=BIB):
    return asyncio.run(tool_registry.execute("write_bibliography", state, bibtex=bibtex))


def _read(state):
    return asyncio.run(tool_registry.execute("read_bibliography", state))


def _h5(state):
    return w_render.hard_lines(state, _pages(state), "")["H5_bibliography"]


@pytest.mark.parametrize("status", ["resolved", "mismatch", "invalid", "unavailable"])
def test_current_observation_binds_exact_written_bytes_and_keeps_fact_status(author, monkeypatch, status):
    async def resolve(kind, identifier, fields):
        return {"status": status, "kind": kind, "identifier": identifier,
                "scope": "bibliographic_identity"}

    monkeypatch.setattr(w_bib, "resolve_reference", resolve)
    _write(author)
    mdir = manuscript_dir(author)
    saved = json.loads((mdir / "bib_check.json").read_text())
    assert saved["input_sha256"] == "sha256:" + hashlib.sha256((mdir / "refs.bib").read_bytes()).hexdigest()
    read = _read(author)
    assert read["input_binding"]["status"] == "current"
    assert read["entries"][0]["check"]["status"] == status
    assert read["bad"] == (["reference"] if status in {"invalid", "mismatch"} else [])
    h5 = _h5(author)
    assert h5["passed"] is (status not in {"invalid", "mismatch"})
    assert h5["unchecked_cited"] == (["reference"] if status == "unavailable" else [])


@pytest.mark.parametrize("old_status", ["resolved", "mismatch", "invalid"])
@pytest.mark.parametrize("edit", ["author", "identifier", "whitespace"])
def test_direct_edit_invalidates_old_verdict_without_network_or_disk_rewrite(author, monkeypatch, old_status, edit):
    calls = []

    async def resolve(kind, identifier, fields):
        calls.append((kind, identifier, fields))
        return {"status": old_status, "kind": kind, "identifier": identifier,
                "scope": "bibliographic_identity", "comparisons": {"author": "mismatch"}}

    monkeypatch.setattr(w_bib, "resolve_reference", resolve)
    _write(author)
    mdir = manuscript_dir(author)
    check_path = mdir / "bib_check.json"
    check_before = check_path.read_bytes()
    original = (mdir / "refs.bib").read_text()
    edited = {"author": original.replace("Lovelace, Ada", "Lovelace, A."),
              "identifier": original.replace("10.5555/example", "10.5555/revised"),
              "whitespace": original + "\n"}[edit]
    (mdir / "refs.bib").write_text(edited, encoding="utf-8")
    read = _read(author)
    assert read["input_binding"]["status"] == "stale"
    assert read["bad"] == [] and read["unchecked"] == ["reference"]
    fact = read["entries"][0]["check"]
    assert fact["status"] == "unavailable" and fact["input_status"] == "stale"
    assert fact["scope"] == "input_binding"
    assert fact["recorded_observation"]["status"] == old_status
    assert fact["recorded_observation"]["identifier"] == "10.5555/example"
    assert "write_bibliography" in fact["reason"]
    h5 = _h5(author)
    assert h5["passed"] and h5["unchecked_cited"] == ["reference"]
    assert check_path.read_bytes() == check_before
    assert len(calls) == 1, "reading/rendering must not silently refresh remote observations"


@pytest.mark.parametrize("observation", ["resolved", "http 404", {"status": "resolved"},
                                         {"status": "mismatch"}, {"status": "invalid"}])
def test_unbound_legacy_observation_is_history_not_current_evidence(author, observation):
    mdir = manuscript_dir(author)
    (mdir / "refs.bib").write_text(BIB, encoding="utf-8")
    path = mdir / "bib_check.json"
    before = json.dumps({"schema_version": 2, "entries": [{"key": "reference", "check": observation}],
                         "bad": ["reference"], "duplicates": []})
    path.write_text(before, encoding="utf-8")
    read = _read(author)
    assert read["input_binding"]["status"] == "unavailable"
    assert read["bad"] == [] and read["unchecked"] == ["reference"]
    check = read["entries"][0]["check"]
    assert check["status"] == "unavailable"
    assert "SHA-256" in check["reason"]
    previous = check["recorded_observation"]
    if isinstance(observation, dict):
        assert previous == observation
    else:
        assert previous["legacy_observation"] == observation
    assert _h5(author)["unchecked_cited"] == ["reference"]
    assert path.read_text() == before


def test_explicit_write_refreshes_corrected_identity_then_detects_a_new_real_mismatch(author, monkeypatch):
    calls = []

    async def resolve(kind, identifier, fields):
        calls.append(fields)
        return {"status": "resolved" if fields["author"] == "Lovelace, Ada" else "mismatch",
                "kind": kind, "identifier": identifier, "scope": "bibliographic_identity"}

    monkeypatch.setattr(w_bib, "resolve_reference", resolve)
    wrong = BIB.replace("Lovelace, Ada", "Other, Person")
    assert _write(author, wrong)["bad"] == ["reference"]
    path = manuscript_dir(author) / "refs.bib"
    path.write_text(BIB, encoding="utf-8")
    assert _read(author)["unchecked"] == ["reference"]
    assert _write(author, path.read_text())["bad"] == []
    assert _read(author)["input_binding"]["status"] == "current"
    assert _read(author)["entries"][0]["check"]["status"] == "resolved"
    assert _h5(author)["unchecked_cited"] == []
    assert _write(author, wrong)["bad"] == ["reference"]
    assert not _h5(author)["passed"]
    assert len(calls) == 3


def test_deleted_entries_do_not_survive_projection_and_duplicates_follow_current_text(author, monkeypatch):
    async def resolve(*args):
        return {"status": "mismatch"}

    monkeypatch.setattr(w_bib, "resolve_reference", resolve)
    _write(author, BIB + "\n" + BIB.replace("reference,", "removed,"))
    path = manuscript_dir(author) / "refs.bib"
    path.write_text(BIB + "\n" + BIB, encoding="utf-8")
    read = _read(author)
    assert [entry["key"] for entry in read["entries"]] == ["reference"]
    assert read["duplicates"] == ["reference"]
    assert read["bad"] == [] and read["unchecked"] == ["reference"]


def test_append_binds_the_complete_saved_bibliography(author, monkeypatch):
    async def resolve(*args):
        return {"status": "resolved"}

    monkeypatch.setattr(w_bib, "resolve_reference", resolve)
    _write(author)
    asyncio.run(tool_registry.execute("write_bibliography", author, mode="append",
                                     bibtex=BIB.replace("reference,", "second,")))
    read = _read(author)
    assert read["input_binding"]["status"] == "current"
    assert set(read["keys"]) == {"reference", "second"}
    assert all(entry["check"]["status"] == "resolved" for entry in read["entries"])


def test_explicit_identity_lookup_observes_imported_bytes_without_rewriting(author, monkeypatch):
    mdir = manuscript_dir(author)
    library = mdir / "refs.bib"
    raw = (BIB + "\r\n% user's annotations\r\n" + BIB.replace("{reference,", "{another,")).encode()
    library.write_bytes(raw)
    looked_up = []

    async def lookup(kind, identifier, fields):
        looked_up.append(identifier)
        return {"status": "mismatch", "metadata": {"title": "Different work"}}

    monkeypatch.setattr(w_bib, "resolve_reference", lookup)
    result = asyncio.run(w_bib._read_bibliography(author, verify_keys=["reference", "absent"]))
    assert result["bad"] == ["reference"] and result["missing_keys"] == ["absent"]
    assert looked_up == ["10.5555/example"] and library.read_bytes() == raw
    assert result["input_binding"]["current_sha256"] == "sha256:" + hashlib.sha256(raw).hexdigest()


def test_peer_review_resolves_current_imported_citations_without_rewriting_bib(author, monkeypatch):
    from nodes.writing.tools import w_bib
    from nodes.writing.tools.w_deliver import manuscript_revision
    mdir = manuscript_dir(author)
    raw = BIB + '\n@article{unused, title={Unused}, doi={10.9999/unused}}\n'
    (mdir / 'refs.bib').write_text(raw)
    (mdir / 'sections/introduction.tex').write_text(r"Evidence \citep[see][p. 5]{reference}.")
    calls = []

    async def resolve(kind, identifier, fields):
        calls.append(identifier)
        return {"status": "mismatch", "kind": kind, "identifier": identifier, "scope": "bibliographic_identity"}

    monkeypatch.setattr(w_bib, "resolve_reference", resolve)
    def review():
        return asyncio.run(w_bib.review_cited_bibliography(author, {"source_manifest": manuscript_revision(author)}))
    first = review()
    assert calls == ["10.5555/example"] and first["bad"] == ["reference"]
    assert (mdir / "refs.bib").read_text() == raw
    assert review()["bad"] == ["reference"] and len(calls) == 1
    assert _read(author)["bad"] == ["reference"] and _h5(author)["unresolvable_cited"] == ["reference"]
    (mdir / 'refs.bib').write_text(raw.replace("10.5555/example", "10.5555/new"))
    assert not _read(author)["bad"]
    review()
    assert calls == ["10.5555/example", "10.5555/new"]


def test_slow_public_reference_cannot_hide_completed_lookups_or_delay_the_review(author, monkeypatch):
    from nodes.writing.tools import w_bib
    mdir = manuscript_dir(author)
    path = mdir / "refs.bib"
    path.write_text(BIB + '\n@article{slow, title={Second}, doi={10.5555/slow}}\n')
    cancelled = []
    async def resolver(kind, identifier, fields):
        if identifier.endswith("slow"):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(identifier)
        return {"status": "resolved", "kind": kind}
    monkeypatch.setattr(w_bib, "resolve_reference", resolver)
    read = asyncio.run(w_bib._verify_current_libraries(author, mdir, [path], [path], {"reference", "slow"}, time_budget=0.1))
    assert [r["check"]["status"] for r in read["entries"]] == ["resolved", "unavailable"]
    assert cancelled == ["10.5555/slow"] and read["bad"] == []

def test_peer_review_retries_only_after_provider_backoff_on_unchanged_library(author, monkeypatch):
    from nodes.writing.tools import w_bib
    from nodes.writing.tools.w_deliver import manuscript_revision
    import types
    mdir = manuscript_dir(author)
    (mdir / "refs.bib").write_text(BIB)
    (mdir / "sections/introduction.tex").write_text(r"See \cite{reference}.")
    clock = [1000.0]
    calls = []
    async def lookup(kind, identifier, fields):
        calls.append(identifier)
        return ({"status": "unavailable", "http_status": 429, "retry_after": "90"} if len(calls) == 1
                else {"status": "mismatch", "comparisons": {"author": "mismatch"}})
    monkeypatch.setattr(w_bib, "resolve_reference", lookup)
    monkeypatch.setattr(w_bib, "time", types.SimpleNamespace(time=lambda: clock[0]))
    def review():
        return asyncio.run(w_bib.review_cited_bibliography(author, {"source_manifest": manuscript_revision(author)}))
    assert review()["unchecked"] == ["reference"]
    clock[0] += 89
    assert review()["unchecked"] == ["reference"] and len(calls) == 1
    clock[0] += 1
    assert review()["bad"] == ["reference"] and len(calls) == 2
    assert review()["bad"] == ["reference"] and len(calls) == 2


def test_ready_export_returns_only_bound_cited_identity_repairs(author, monkeypatch):
    from nodes.writing.tests.test_author_delivery import _rendered
    from nodes.writing.tools.w_deliver import _submit_manuscript
    directory = manuscript_dir(author)
    (directory / "refs.bib").write_text(BIB + '\n@article{unused,title={Other},doi={10.5555/unused}}')
    _rendered(author)
    calls = []
    async def deposited(kind, identifier, fields):
        calls.append(identifier)
        return {"status": "mismatch", "identifier": identifier, "comparisons": {"author": "mismatch"},
                "metadata": {"title": "An actual study", "families": ["Lovelace"], "given_names": ["B."]}}
    monkeypatch.setattr(w_bib, "resolve_reference", deposited)
    draft = asyncio.run(_submit_manuscript(author, quality_status="draft"))
    assert draft["status"] == "success" and not calls
    ready = asyncio.run(_submit_manuscript(author, quality_status="ready"))
    assert ready["status"] == "success" and calls == ["10.5555/example"]
    finding, = ready["cited_identity_discrepancies"]
    assert finding["key"] == "reference" and finding["given_names"] == ["B."]
    assert any("reference" in gap for gap in ready["known_gaps"])


def test_work_groups_are_local_cross_library_and_recomputed_from_exact_inputs(tmp_path):
    a, b = tmp_path / "a.bib", tmp_path / "b.bib"
    a.write_text("@misc{alpha, archivePrefix={arXiv},eprint={2501.90001}}\n"
                 "@article{delta, doi={10.5555/demo.test}}")
    b.write_text("@misc{beta, url={https://arxiv.org/pdf/2501.90001v2.pdf}}\n"
                 "@article{gamma, doi={https://doi.org/10.5555/DEMO.TEST}}")
    first = w_bib.load_bibliography_check(tmp_path)
    assert first["duplicates"] == []
    arxiv, doi = first["duplicate_works"]
    assert arxiv["keys"] == ["alpha", "beta"] and arxiv["versions"] == ["", "v2"]
    assert arxiv["status"] == "needs_review"
    assert doi["keys"] == ["delta", "gamma"] and doi["work_id"] == "doi:10.5555/demo.test"
    assert [r["source_path"] for r in doi["locations"]] == ["a.bib", "b.bib"]
    assert first == w_bib.load_bibliography_check(tmp_path)
    b.write_text("@misc{alpha, title={Other work}}\n@misc{ambiguous,eprint={2501.90001}}")
    changed = w_bib.load_bibliography_check(tmp_path)
    assert changed["duplicates"] == ["alpha"] and not changed["duplicate_works"]
    assert {r["key"] for r in changed["unidentified_entries"]} == {"alpha", "ambiguous"}
    b.unlink()
    assert not w_bib.load_bibliography_check(tmp_path)["duplicates"]


def test_cited_groups_include_nocite_without_rewriting_or_unifying_versions(author, monkeypatch):
    async def offline(*args):
        return {"status": "unavailable", "reason": "offline"}

    monkeypatch.setattr(w_bib, "resolve_reference", offline)
    bib = (BIB + "\n@article{alt,title={Other title}, url={https://doi.org/10.5555/EXAMPLE}}\n"
           "@misc{v1,title={Same},eprinttype={arXiv},eprint={2501.90001v1}}\n"
           "@misc{v2,title={Same},doi={10.48550/arXiv.2501.90001v2}}\n"
           "@misc{independent,title={Same},doi={10.5555/independent}}")
    written = _write(author, bib)
    assert written["duplicate_works"] == _read(author)["duplicate_works"]
    arxiv, doi = written["duplicate_works"]
    assert arxiv["keys"] == ["v1", "v2"] and arxiv["versions"] == ["v1", "v2"]
    assert doi["conflicts"] == ["title"]
    assert not _h5(author)["cited_duplicate_works"]
    mdir = manuscript_dir(author)
    (mdir / "sections/introduction.tex").write_text(r"\cite{reference}\nocite{alt} % \nocite{*}")
    result = asyncio.run(w_bib.review_cited_bibliography(author, {}))
    assert result["cited_duplicate_works"] == _h5(author)["cited_duplicate_works"]
    assert [r["cited_keys"] for r in result["cited_duplicate_works"]] == [["alt", "reference"]]
    assert (mdir / "refs.bib").read_text() == bib + "\n"
    (mdir / "refs.bib").write_text(BIB)
    assert not _read(author)["duplicate_works"]
