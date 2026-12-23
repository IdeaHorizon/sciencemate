"""Controlled timings for the literature archive. No network access or sleeps."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from core.state import State
from nodes.literature.tools import archive_papers as archive, paper_images, reading, scihub_fetcher
from nodes.literature.tests.test_public_reading import pdf_bytes


@pytest.fixture
def run(tmp_path, monkeypatch):
    calls = []
    clock = SimpleNamespace(now=0, latency=0)
    clock.monotonic = clock.time = lambda: clock.now
    monkeypatch.setattr(archive, "time", clock)
    monkeypatch.setenv("HARNESS_FULLTEXT_BUDGET_SECONDS", "5")
    for mod in (archive, scihub_fetcher):
        monkeypatch.setattr(mod, "paper_cache_dir", lambda: str(tmp_path))

    def download(paper, output_dir, **kw):
        calls.append(("paper", paper.title))
        clock.now += 1
        path = Path(output_dir) / "paper.pdf"
        path.write_bytes(pdf_bytes(paper.title, ""))
        return dict(pdf_path=str(path), source="fake", text="study " * 100)

    def image(record, output_dir, **kw):
        calls.append(("image", record["title"]))
        clock.now += clock.latency
        return {"status": "unavailable"}

    def extract(record, folder, **kw):
        path = Path(folder) / "figure" / "fig.png"
        path.write_bytes(b"figure")
        return {"status": "available", "path": str(path)}

    monkeypatch.setattr(archive, "get_full_text", download)
    monkeypatch.setattr(archive, "fetch_paper_image_url", image)
    monkeypatch.setattr(archive, "extract_paper_image", extract)
    state = State.new("literature", tmp_path / "runs")

    async def submit(order):
        batch = [{"title": title, "url": "https://example.invalid/" + title} for title in order]
        result = await archive._archive_papers(state, json.dumps(batch), "budget")
        return result, reading._manifest(state, result["artifact_id"])["papers"]

    return submit, calls, clock, state


@pytest.mark.asyncio
@pytest.mark.parametrize("order,latency", [("AB", 4), ("BA", 4), ("AB", 0)])
async def test_every_full_text_before_any_image(run, order, latency):
    submit, calls, clock, _ = run
    clock.latency = latency
    result, rows = await submit(order)
    assert calls[:2] == [("paper", title) for title in order]
    assert result["downloaded_count"] == 2 and result["deferred_count"] == 0
    assert [r["title"] for r in rows] == list(order)
    assert result["figure_deferred_count"] == (2 if latency else 0)
    if latency:
        assert len(calls) == 3
        for row in rows:
            assert row["image"]["reason"] == "image_budget_exhausted"
            status = json.loads((Path(row["article_dir"]) / "manifest.json").read_text())
            assert status["components"]["figure"]["retry_eligible"]
            assert not status["components"]["paper"]["retry_eligible"]
    calls.clear()
    clock.latency = 0
    resumed, again = await submit(order[::-1] + order)
    assert [r["title"] for r in again] == list(order)
    assert all(r["image"]["status"] == "available" for r in again)
    assert calls == ([("image", title) for title in order[::-1]] if latency else [])
    assert resumed["figure_deferred_count"] == 0


@pytest.mark.asyncio
async def test_real_fulltext_deadline_still_defers_only_unstarted_papers(run):
    submit, calls, _, _ = run
    result, rows = await submit("ABCADFE")
    assert calls == [("paper", title) for title in "ABCDF"]
    assert result["deferred_count"] == 1
    assert rows[-1]["fulltext_reason"] == "fulltext_budget_exhausted"
    assert result["fetch_failed_count"] == 0


@pytest.mark.asyncio
async def test_cancel_during_figures_preserves_index_and_resumes_only_missing_assets(run, monkeypatch):
    submit, calls, _, state = run
    fetch = archive.fetch_paper_image_url

    def interrupt(row, *args, **kwargs):
        if row["title"] == "B":
            raise asyncio.CancelledError()
        return fetch(row, *args, **kwargs)

    monkeypatch.setattr(archive, "fetch_paper_image_url", interrupt)
    with pytest.raises(asyncio.CancelledError):
        await submit("AB")
    saved = state.read_artifact("literature_index__budget")
    assert [r["title"] for r in json.loads(saved["content"])["papers"]] == ["A", "B"]
    calls.clear()
    monkeypatch.setattr(archive, "fetch_paper_image_url", fetch)
    result, rows = await submit("BA")
    assert calls == [("image", "B")]
    assert result["downloaded_count"] == 2 and rows[0]["title"] == "A"


@pytest.mark.asyncio
async def test_failed_figure_index_update_keeps_readable_papers(run, monkeypatch):
    submit, _, _, _ = run
    original = archive._write_article_index

    def write(row, directory):
        if row["title"] == "A" and row.get("figure_status") == "available":
            raise OSError("optional image index unavailable")
        return original(row, directory)

    monkeypatch.setattr(archive, "_write_article_index", write)
    result, rows = await submit("AB")
    assert result["downloaded_count"] == 2
    assert [row["figure_status"] for row in rows] == ["deferred", "available"]
    assert rows[0]["figure_failure_reason"] == "image_index_update_failed"


def test_image_requests_and_redirects_share_one_deadline(tmp_path, monkeypatch):
    now = [10.0]
    calls = []
    real_client = httpx.Client

    def respond(request):
        calls.append(request.extensions["timeout"]["read"])
        now[0] += 1
        return httpx.Response(302, headers={"location": "/next"})

    monkeypatch.setattr(paper_images, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(paper_images.httpx, "Client",
                        lambda **kw: real_client(transport=httpx.MockTransport(respond), **kw))
    out = paper_images.fetch_paper_image_url(
        {"title": "test", "url": "https://example.invalid/paper"}, str(tmp_path), timeout=1.5, deadline=12)
    assert calls == [1.5, 1.0]
    assert out["reason"] == "image_budget_exhausted"
