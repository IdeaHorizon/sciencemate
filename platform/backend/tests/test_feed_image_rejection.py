import hashlib
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from app.api.v1 import feed
from app.services.feed import image_proxy
from nodes.literature.tools.literature_catalog import upsert_paper
from shared.contrib import paper_image_policy as policy


def test_malformed_image_url_leaves_other_records_processable():
    assert policy.image_url_rejection_reason("https://[broken", paper_doi="10.1234/owner") == "malformed_image_url"


@pytest.mark.parametrize(("digest", "size"), [
    ("762075d322dd26d6b0a14130a9160f33b44499c3d4194b4c4d2257c142b44054", 9790),
    ("41f823f275245c5b211c43e6b89056f42c87e803dd6407015d865a246aaedb61", 21182),
    ("92a3c126da1788d1257609f8e9d5113379011bd98c65fcfcce47d5e430e60695", 21969),
    ("63e92175e3791ef002902548312fdfbbd47d853e496ffc158481f9891e96c47a", 7634),
    ("de5409f3b3e02016679c65c13733c969991d98b4c1a3a5bc19509b22c7915aac", 5964),
    ("32be0ad1580c55a799072c8b1c371c354e15d4f505c178dcfb9a352dbc4522a6", 11801),
])
def test_publisher_logos_badges_and_qr_codes_need_an_exact_match(digest, size):
    assert policy.may_have_known_ui_image_size(size)
    assert policy.image_record_needs_replacement({"sha256": digest, "status": "available"})
    assert not policy.image_bytes_rejection_reason(b"x" * size)
    assert not policy.image_record_needs_replacement({"status": "generated", "remote_attempt": {"sha256": digest}})


@pytest.mark.parametrize(("url", "reason"), [
    ("https://arxiv.org/static/base/2.0/images/funders/new-foundation.png", "website_brand_asset"),
    ("https://static.ws.126.net/app/include/common_nav/images/new-app-code.jpg", "website_ui_asset"),
    ("https://nurimedia-upload.s3.ap-northeast-2.amazonaws.com/service/banner/next.webp", "website_advertisement"),
    ("https://www.university.test/_upload/tpl/12/template/images/list_banner.jpg", "website_brand_asset"),
    ("https://static.leiphone.com/uploads/new/banner/new-ad.jpeg", "website_advertisement"),
    ("https://arxiv.org/html/2611.12345v1/figures/funders.png", ""),
    ("https://static.ws.126.net/paper/qr-code-experiment.jpg", ""),
    ("https://imgqn.smm.cn/production/admin/company/different.jpg", ""),
    ("https://www.nanoge.org/static/abstracts/experiment", ""),
    ("https://www.nanoge.org/static/events/other-image", ""),
    ("https://zenodo.org/static/images/zenodo-og.png?v=2", "website_brand_asset"),
    ("https://zenodo.org/records/42/files/zenodo-og.png", ""),
    ("https://journal.test/ojs/templates/images/ojs_brand.png", "website_brand_asset"),
    ("https://journal.test/templates/images/omp_brand.png", "website_brand_asset"),
    ("https://journal.test/templates/images/graph.png", ""),
    ("https://journal.test/.within.website/x/cmd/anubis/static/img/pensive.webp", "captcha_or_anti_bot"),
    ("https://journal.test/figures/anubis/pensive.webp", ""),
])
def test_article_image_policy_scopes_site_decoration_to_its_published_location(url, reason):
    assert policy.image_url_rejection_reason(url) == reason


def test_archived_logo_is_recognized_even_when_its_url_was_lost():
    logo = {"sha256": "664c4085fc1111ba14efbc65c3b09ed81190509c81954afe321bbe495e8f270f"}
    assert policy.image_record_needs_replacement(logo)
    assert not policy.image_record_needs_replacement({"status": "generated", "remote_attempt": logo})
    assert not policy.image_record_needs_replacement({"status": "unavailable", **logo})


@pytest.mark.asyncio
async def test_proxy_rejects_known_ui_url_before_reading_memory_cache():
    url = "https://openalex.org/brand-assets/openalex-mark-square.png"
    image_proxy._cache[url] = (b"cached bad image", "image/png", url)
    try:
        with pytest.raises(image_proxy.ImageUnavailable, match="website_brand_asset"):
            await image_proxy.fetch(url)
    finally:
        image_proxy.clear_cache()


@pytest.mark.asyncio
async def test_proxy_rejects_known_image_bytes_on_new_host(monkeypatch):
    content = b"confirmed shared UI bitmap"
    monkeypatch.setitem(policy.KNOWN_UI_IMAGE_HASHES, hashlib.sha256(content).hexdigest(),
                        "website_brand_asset")
    real_client = httpx.AsyncClient
    monkeypatch.setattr(image_proxy.httpx, "AsyncClient", lambda **kw: real_client(
        transport=httpx.MockTransport(lambda req: httpx.Response(
            200, content=content, headers={"content-type": "image/png"},
        )), **kw,
    ))
    with pytest.raises(image_proxy.ImageUnavailable, match="website_brand_asset"):
        await image_proxy.fetch("https://publisher.test/renamed-asset.png")


@pytest.mark.asyncio
async def test_redirected_figure_remains_scoped_to_its_article_on_cache_hit(monkeypatch):
    alias = "https://publisher.test/figure.png"
    cdn = "https://media.springernature.com/full/springer-static/image/art%3A10.1234%2Fowner/MediaObjects/fig1.png"
    requested = []

    def serve(request):
        requested.append(str(request.url))
        if str(request.url) == alias:
            return httpx.Response(302, headers={"Location": cdn})
        return httpx.Response(200, content=b"figure", headers={"Content-Type": "image/png"})

    client = httpx.AsyncClient
    monkeypatch.setattr(image_proxy.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(serve), **kw))
    image_proxy.clear_cache()
    try:
        with pytest.raises(image_proxy.ImageUnavailable, match="foreign_article_image"):
            await image_proxy.fetch(alias, paper_doi="10.1234/other")
        assert await image_proxy.fetch(alias, paper_doi="10.1234/owner") == (b"figure", "image/png")
        with pytest.raises(image_proxy.ImageUnavailable, match="foreign_article_image"):
            await image_proxy.fetch(alias, paper_doi="10.1234/other")
        assert requested == [alias, cdn, alias, cdn]
    finally:
        image_proxy.clear_cache()


@pytest.mark.asyncio
@pytest.mark.parametrize(("url", "blocked"), [
    ("https://captcha.perfdrive.com/captcha-public/images/ss_captcha.png", True),
    ("https://publisher.test/fig1.png", False),
    ("https://arxiv.org/static/base/1.0.1/images/funders/simons-foundation.png", True),
    ("https://media.springernature.com/lw685/springer-static/image/art%3A10.1234%2Fother/MediaObjects/fig1.png", True),
    ("https://media.springernature.com/lw685/springer-static/image/art%3A10.1234%2Fcheck/MediaObjects/fig1.png", False),
])
async def test_local_catalog_filters_ui_asset_but_keeps_real_figures(
    tmp_path, monkeypatch, url, blocked,
):
    figure = tmp_path / "paper" / "figure.png"
    figure.parent.mkdir()
    Image.new("RGB", (300, 180), "red").save(figure)
    upsert_paper(tmp_path, {
        "doi": "10.1234/check", "title": "Real paper",
        "image": {
            "path": str(figure), "status": "available",
            "url": url,
        },
    })
    monkeypatch.setattr(feed, "literature_papers_root", lambda: tmp_path)
    item = SimpleNamespace(extra={}, canonical_key="doi:10.1234/check", url="https://publisher.test/article")
    assert feed._local_literature_figure(item) == (None if blocked else figure)


@pytest.mark.asyncio
async def test_rejected_catalog_and_remote_image_fall_back_to_generated_cover(tmp_path, monkeypatch):
    monkeypatch.setattr(feed, "literature_papers_root", lambda: tmp_path)
    item = SimpleNamespace(
        id="item", extra={}, url="https://doi.org/10.1/check", title="Real paper",
        image_url="https://openalex.org/brand-assets/openalex-mark-square.png",
        venue="Journal", domains=[], source_id=None,
    )

    class DB:
        async def scalar(self, statement):
            return item

    monkeypatch.setattr(feed, "_visible_clause", lambda user: True)
    response = await feed.get_item_image("item", user=SimpleNamespace(), db=DB())
    assert response.media_type == "image/svg+xml"
    assert b"Real paper" in response.body


@pytest.mark.asyncio
async def test_funder_image_falls_back_to_cached_journal_cover(monkeypatch, tmp_path):
    funder = "https://arxiv.org/static/base/1.0.1/images/funders/simons-foundation.png"
    figure = tmp_path / "old-paper-figure.png"
    Image.new("RGB", (336, 96), "white").save(figure)
    doi = "10.1234/experiment"
    upsert_paper(tmp_path, {
        "doi": doi, "title": "Battery experiment",
        "image": {"status": "available", "url": funder, "path": str(figure)},
    })
    item = SimpleNamespace(
        id="battery", extra={"doi": doi}, url="https://doi.org/" + doi,
        title="Battery experiment", image_url=funder, venue="Battery Journal", domains=[], source_id=None,
    )

    class DB:
        async def scalar(self, statement):
            return item

    monkeypatch.setattr(feed, "literature_papers_root", lambda: tmp_path)
    monkeypatch.setattr(feed, "_visible_clause", lambda user: True)
    monkeypatch.setattr(feed.thumbnail, "cache_path", lambda item_id: tmp_path / "no-pdf.png")
    monkeypatch.setattr(feed.journal_covers, "get_or_schedule", lambda item: ((b"journal cover", "image/jpeg"), False))
    response = await feed.get_item_image(item.id, user=SimpleNamespace(), db=DB())
    assert response.headers["X-Feed-Image-Kind"] == "journal_cover"
    assert response.body == b"journal cover"
