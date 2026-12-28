"""The author may act on the editor's concerns even when the original text is preferred."""

from types import SimpleNamespace

import pytest

from nodes.writing import publication


@pytest.fixture
def request_data(monkeypatch):
    meta = {"source_revision": "source", "pdf_sha256": "paper"}
    page = {"status": "current", **meta, "visual": {"status": "unverified"}}
    monkeypatch.setattr(publication, "delivery_metadata", lambda row: row["metadata"])
    state = SimpleNamespace(artifact_versions=lambda key: [{"version": 1, "metadata": meta}])
    packet = {"evidence": {"data.csv": "a,b"}, "truncated_materials": ["data.csv"]}
    monkeypatch.setattr(publication, "_pages", lambda state, visual=None: visual or page)
    return state, {"artifact": {"id": "paper", "version": 1}}, packet, page


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["pdf_sha256", "source_revision"])
async def test_author_never_binds_another_proof(request_data, mismatch):
    state, original, packet, page = request_data

    async def observe(state, key):
        assert key == "editor_document:0:paper"
        return {**page, mismatch: "unrelated"}

    with pytest.raises(ValueError, match="changed during page inspection"):
        await publication.materials(state, original, packet, 0, observe)
    page[mismatch] = "already changed"
    with pytest.raises(ValueError, match="does not match retained"):
        await publication.materials(state, original, packet, 0, observe)


@pytest.mark.asyncio
async def test_visual_budget_does_not_create_a_fictitious_observation(request_data, monkeypatch):
    state, original, packet, page = request_data
    monkeypatch.setattr(publication, "remaining", lambda state: 220)
    result = await publication.materials(state, original, packet, 1, pytest.fail)
    assert result["document"]["visual"]["status"] == "unverified"
    assert result["evidence_index"] == [{"path": "data.csv", "excerpt": True}]


def test_rejected_text_still_routes_the_display_issue_without_authorizing_a_new_plot(monkeypatch):
    question = {
        "owner": "postprocess",
        "location": "Fig. 2",
        "problem": "Axis clips labels",
        "request": "Check the original PDF at print scale",
    }
    edit = {"outcome": "kept", "publication_review": {"actions": [question]}}
    work = {"editorial": edit}
    state = SimpleNamespace()
    assert publication.author_pass(state, work)
    assert "Axis clips labels" in publication.guidance(work)
    assert "Fig. 2" in publication.guidance(work, layout=True)
    monkeypatch.setattr(publication, "remaining", lambda _: 90)
    assert not publication.author_pass(state, work)
    assert "Axis clips labels" in publication.guidance(work, layout=True)
    assert not publication.author_pass(state, {"editorial": {"outcome": "adopted"}})
