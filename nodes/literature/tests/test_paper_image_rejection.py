import json
import time

import httpx
import pytest

from nodes.literature.tools import paper_images as images
from shared.contrib import paper_image_policy as policy


CAPTCHA = "https://captcha.perfdrive.com/captcha-public/images/ss_captcha.png"
BRAND = "https://openalex.org/brand-assets/openalex-mark-square.png"
PNG = b"\x89PNG\r\n\x1a\n" + b"test" * 100


@pytest.mark.parametrize("url", [
    CAPTCHA, BRAND, "https://publisher.test/images/loading.gif",
    "https://publisher.test/assets/spinner.png",
    "https://publisher.test/cdn-cgi/challenge-platform/picture.png",
])
def test_ui_assets_rejected_even_as_explicit_or_cached_images(tmp_path, monkeypatch, url):
    requested = []
    real_client = httpx.Client

    def handle(request):
        requested.append(str(request.url))
        return httpx.Response(200, text="<html><title>Article</title></html>",
                              headers={"content-type": "text/html"})

    monkeypatch.setattr(images.httpx, "Client",
                        lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw))
    path = tmp_path / "image_urls.json"
    path.write_text(json.dumps({"10.1/test": {"url": url, "ts": time.time()}}))
    result = images.fetch_paper_image_url(
        {"doi": "10.1/test", "image_url": url, "url": "https://publisher.test/article"},
        str(tmp_path),
    )
    assert result["status"] == "unavailable"
    assert url not in requested
    assert "10.1/test" not in json.loads(path.read_text())
    materialized = images.materialize_image_url({"url": url}, str(tmp_path), {})
    assert materialized["status"] == "unavailable"
    assert not (tmp_path / "images").exists()


@pytest.mark.parametrize("html", [
    '<title>Just a moment...</title><meta property="og:image" content="/image.png">',
    '<html><img src="https://captcha.perfdrive.com/captcha-public/images/ss_captcha.png"></html>',
])
def test_http_200_verification_page_has_no_eligible_figures(html):
    assert policy.challenge_page(html)
    assert images._image_url_from_html(html, "https://publisher.test/article") == ""


def test_article_context_and_lazy_figure_win_over_brand_metadata():
    html = f'''<meta content="{BRAND}" property="og:image">
    <img src="/random-ui.png">
    <figure><img src="/loading.gif" data-src="/paper-gr1.png" alt="Figure 1"></figure>'''
    assert images._image_urls_from_html(html, "https://publisher.test/article") == [
        "https://publisher.test/paper-gr1.png",
    ]


def test_scientific_fingerprint_or_captcha_research_is_not_rejected():
    html = '''<title>Fingerprint classification for CAPTCHA research</title>
    <meta name="citation_title" content="Fingerprint classification">
    <figure><img src="/papers/fig1.png"></figure>'''
    assert not policy.challenge_page(html)
    assert images._image_url_from_html(html, "https://publisher.test/article").endswith("/fig1.png")
    assert not policy.image_url_rejection_reason(
        "https://publisher.test/photos/Live-Event-Default-NO-LOGO.jpg",
    )


@pytest.mark.parametrize(("url", "digest"), [
    ("https://1.bp.blogspot.com/-LP3zNNN0eQo/YbS0odpZJOI/AAAAAAAAXng/Ygp67-LfJL86Rz9v9RxSC2N-e7wwvE_xACNcBGAsYHQ/"
     "w292-h127/BARCODE_2809115900.png", "772ff15828f66df712bfe40d1dc893245f5917f146727c5d4ef1ba2c9b53e269"),
    ("https://www.cas.cn/images/dsb01_20251217.png", "8e871b22a18010be7f872b6e682db5eb149e91ddac642ab01d5b9a3e648e747a"),
    ("https://img.book118.com/sr1/M00/06/1A/wKh2AmAXcxeIFgmvAAAJ3V1IH_QAACgfwBRXqQAAAn1226.png",
     "fa8963f56f9a6d8dc43d477d7388bf440ac880edd687148e57c87bd767882817"),
    ("https://chem.xmu.edu.cn/dfiles/11257/images/chemwx.gif", "33e466d09684b108eb6961cc7f343ee10308fe2f481b073b177523c91d9057ab"),
    ("https://www.sciltp.com/static/images/Cq0F5dvR.png", "74ae9e26f58804ce23ea61c95ac3e428497106c8f57af9f089369d699fbda807"),
])
def test_known_publication_page_assets_are_rejected_by_url_or_archived_digest(url, digest):
    assert policy.image_url_rejection_reason(url)
    assert policy.image_record_needs_replacement({"status": "available", "url": url})
    assert policy.image_record_needs_replacement({"status": "available", "sha256": digest})


def test_site_widgets_do_not_displace_figures_about_barcodes_or_social_networks():
    html = '''<head><meta property="og:image" content="/image-1.png"></head>
        <header><a class="xsdlogotop"><img src="/image-1.png"></a></header>
        <div id="customblock-ISSN"><figure><img src="/image-2.png"></figure></div>
        <li class="socialnet"><figure><img src="/image-3.png"></figure></li>
        <div class="article-metrics-widget"><figure><img src="/image-4.png"></figure></div>
        <article><section id="social-network"><figure><img src="/qr-code.png"></figure>
        <figure><img src="/barcode.png"></figure></section></article>'''
    assert images._image_urls_from_html(html, "https://journal.test/article") == [
        "https://journal.test/qr-code.png", "https://journal.test/barcode.png",
    ]


@pytest.mark.parametrize(("content_class", "attachment", "figure"), [
    ("trs_editor_view TRS_UEDITOR", 'data-uploadpic="uploaded.png"', "/W020161.png"),
    ("v_news_content", 'vsbhref="vurl"', "/virtual_attach_file.vsb?id=12"),
])
def test_uploaded_image_in_the_news_article_wins_over_site_metadata(content_class, attachment, figure):
    html = f'''<head><meta property="og:image" content="/share.png"></head>
        <div class="template"><img {attachment} src="/template-slide.png"></div>
        <div class="{content_class}"><p><img {attachment} src="{figure}"></p></div>'''
    urls = images._image_urls_from_html(html, "https://campus.test/article")
    assert urls == ["https://campus.test" + figure, "https://campus.test/share.png"]


def test_graphical_abstract_image_beats_site_metadata():
    html = '''<head><meta property="og:image" content="/share.png"></head>
        <h2>Graphical Abstract</h2><div><img src="/articles/graphical-abstract/2026/TOC.png"></div>'''
    assert images._image_url_from_html(html, "https://publisher.test/article").endswith("/TOC.png")


def test_open_journal_systems_index_is_not_an_article_source():
    html = '''<head><meta name="generator" content="Open Journal Systems 2.4.7.1"></head>
        <figure><img src="/experiment.png"></figure>'''
    doi = "10.1234/example"
    assert images._article_image_candidates(html, "https://journal.test/esta/index", doi)[0] == []
    assert images._article_image_candidates(html, "https://journal.test/esta/article/view/12", doi)[0] == [
        ["https://journal.test/experiment.png"],
    ]
    with_article_doi = html.replace("</head>", '<meta name="citation_doi" content="10.1234/example"></head>')
    assert images._article_image_candidates(with_article_doi, "https://journal.test/index.php", doi)[0]
    assert not images._article_image_candidates(with_article_doi, "https://journal.test/index.php", "10.1234/other")[0]


def test_failed_first_image_does_not_hide_next_article_figure(tmp_path, monkeypatch):
    real_client = httpx.Client

    def handle(request):
        if request.url.path == "/article":
            return httpx.Response(200, headers={"content-type": "text/html"}, text=
                                  '<figure><img src="/fig1.png"><img src="/fig2.png"></figure>')
        if request.url.path == "/fig1.png":
            return httpx.Response(404)
        return httpx.Response(200, headers={"content-type": "image/png"}, content=PNG)

    monkeypatch.setattr(images.httpx, "Client",
                        lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw))
    result = images.fetch_paper_image_url(
        {"doi": "10.1/test", "url": "https://publisher.test/article"}, str(tmp_path),
    )
    assert result["url"] == "https://publisher.test/fig2.png"


def test_openalex_record_page_is_not_used_as_image_source(tmp_path, monkeypatch):
    requested = []
    real_client = httpx.Client

    def handle(request):
        requested.append(str(request.url))
        return httpx.Response(403)

    monkeypatch.setattr(images.httpx, "Client",
                        lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw))
    result = images.fetch_paper_image_url(
        {"doi": "10.1/test", "source": "openalex", "url": "https://openalex.org/W123"},
        str(tmp_path),
    )
    assert requested == ["https://doi.org/10.1/test"]
    assert result["status"] == "unavailable"


def test_redirect_to_verification_image_is_rejected(tmp_path, monkeypatch):
    real_client = httpx.Client

    def handle(request):
        if request.url.host == "publisher.test":
            return httpx.Response(302, headers={"location": CAPTCHA})
        return httpx.Response(200, headers={"content-type": "image/png"}, content=PNG)

    monkeypatch.setattr(images.httpx, "Client",
                        lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw))
    result = images.materialize_image_url(
        {"url": "https://publisher.test/image"}, str(tmp_path), {},
    )
    assert result["status"] == "unavailable"
    assert result["reason"] == "captcha_or_anti_bot"


def test_bad_archived_figure_does_not_short_circuit_reacquisition(tmp_path, monkeypatch):
    from nodes.literature.tools import archive_papers as archive
    root = tmp_path / "papers"
    paper = {"doi": "10.1/test", "title": "Real research", "index_status": "acquired",
             "image": {"status": "available", "url": CAPTCHA, "path": "/old.png"}}
    layout = archive._article_layout(str(root), paper)
    archive._write_article_index(paper, layout["index"])
    attempts = []

    def unavailable(record, output_dir):
        attempts.append(record["doi"])
        return {"status": "unavailable", "reason": "captcha_or_anti_bot"}

    monkeypatch.setattr(archive, "fetch_paper_image_url", unavailable)
    result = archive.archive_index_and_figure(paper, str(root))
    assert attempts == ["10.1/test"]
    assert result["image"]["fallback"] == "title_card"
    assert result["figure_status"] == "failed"


def test_ready_foreign_figure_is_replaced_once_on_subscription_refresh(tmp_path, monkeypatch):
    from nodes.literature.tools import archive_papers as archive

    host = "https://media.springernature.com/full/springer-static/image/art%3A"
    doi = "10.1007/s10994-025-06955-2"
    other_doi = "10.1038/s41540-021-00189-3"
    foreign_url = host + other_doi.replace("/", "%2F") + "/MediaObjects/Kitano_Fig1.png"
    own_url = host + doi.replace("/", "%2F") + "/MediaObjects/Kramer_Fig1.png"
    stale = {
        "doi": doi, "title": "Automated Scientific Discovery", "abstract": "Abstract.",
        "index_status": "acquired", "figure_status": "acquired", "fulltext_status": "downloaded",
        "literature_preparation": "ready", "profile_user_ids": ["reader"],
        "image": {"status": "available", "url": foreign_url, "path": "/old.png"},
    }
    correct = {**stale, "doi": other_doi, "title": "Nobel Turing Challenge"}
    for paper in (stale, correct):
        archive._write_article_index(paper, archive._article_layout(str(tmp_path), paper)["index"])

    # An index-only refresh need only supply the existing DOI.
    archived = archive.archive_indexes_only([{"doi": key} for key in (doi, other_doi)], str(tmp_path))
    assert [r["literature_preparation"] for r in archived] == ["pending", "ready"]
    assert archived[0]["figure_failure_reason"] == "foreign_article_image"
    attempts = []

    def fetch(record, _index):
        attempts.append(record["doi"])
        return {"status": "available", "url": own_url}

    monkeypatch.setattr(archive, "fetch_paper_image_url", fetch)
    monkeypatch.setattr(archive, "materialize_image_url",
                        lambda remote, *_args, **_kwargs: {**remote, "path": "/corrected.png"})
    first = archive.complete_missing_figures(str(tmp_path), profile_user_id="reader", catalog_keys=[doi, other_doi])
    assert first["completed"] == 1
    # An old projection arriving after repair must not overwrite the replacement.
    reindexed = archive.archive_indexes_only([archived[0]], str(tmp_path))[0]
    assert reindexed["image"]["url"] == own_url
    assert reindexed["literature_preparation"] == "ready"
    skipped = archive.archive_index_and_figure(archived[0], str(tmp_path))
    assert skipped["image"]["url"] == own_url
    assert skipped["figure_status"] == "acquired"
    second = archive.complete_missing_figures(str(tmp_path), profile_user_id="reader", catalog_keys=[doi, other_doi])
    assert second["candidates"] == 0
    assert attempts == [doi]


def test_website_badge_replaced_by_title_card_is_not_requeued(tmp_path, monkeypatch):
    from nodes.literature.tools import archive_papers as archive

    doi = "10.1234/battery"
    paper = {
        "doi": doi, "title": "Battery anodes", "abstract": "Abstract.",
        "index_status": "acquired", "figure_status": "acquired", "literature_preparation": "ready",
        "profile_user_ids": ["reader"], "image": {"status": "available", "url": BRAND},
    }
    archive._write_article_index(paper, archive._article_layout(str(tmp_path), paper)["index"])
    [queued] = archive.archive_indexes_only([{"doi": doi}], str(tmp_path))
    assert queued["literature_preparation"] == "pending"
    assert queued["figure_failure_reason"] == "website_brand_asset"

    attempts = []
    def no_figure(record, _index):
        attempts.append(record["doi"])
        return {"status": "unavailable", "reason": "no_image_metadata"}

    monkeypatch.setattr(archive, "fetch_paper_image_url", no_figure)
    result = archive.complete_missing_figures(str(tmp_path), profile_user_id="reader", catalog_keys=[doi])
    assert result["completed"] == 1
    # A delayed repair job still carrying the old badge cannot resurrect it.
    preserved = archive.archive_index_and_figure(queued, str(tmp_path))
    assert preserved["image"]["fallback"] == "title_card"
    assert preserved["image"]["replaced_figure_reason"] == "website_brand_asset"
    [refreshed] = archive.archive_indexes_only([queued], str(tmp_path))
    assert refreshed["literature_preparation"] == "ready"
    assert refreshed["image"] == preserved["image"]
    for kwargs in ({}, {"profile_user_id": "reader", "catalog_keys": [doi]}):
        assert archive.complete_missing_figures(str(tmp_path), **kwargs)["candidates"] == 0
    assert attempts == [doi]

    # An ordinary fallback with no prior wrong image remains retryable.
    ordinary = {**refreshed, "doi": "10.1234/ordinary", "image": dict(refreshed["image"])}
    del ordinary["image"]["replaced_figure_reason"]
    archive.archive_indexes_only([ordinary], str(tmp_path))
    assert [row["doi"] for row in archive.retry_asset_records(tmp_path, limit=1, skip_replaced_figures=True)] == [ordinary["doi"]]


@pytest.mark.parametrize("transient", ["network_timeout", "http_429", "http_5xx"])
def test_temporarily_blocked_website_badge_replacement_can_recover(tmp_path, monkeypatch, transient):
    from nodes.literature.tools import archive_papers as archive

    paper = {"doi": "10.1234/battery", "title": "Battery anodes", "abstract": "Abstract.",
             "image": {"status": "available", "url": BRAND}, "literature_preparation": "ready"}
    [pending] = archive.archive_indexes_only([paper], str(tmp_path))
    responses = iter([
        {"status": "unavailable", "reason": "no_image_metadata", "failure_reasons": ["no_image_metadata", transient]},
        {"status": "available", "url": "https://publisher.test/figure.png"},
    ])
    monkeypatch.setattr(archive, "fetch_paper_image_url", lambda *_: next(responses))
    monkeypatch.setattr(archive, "materialize_image_url", lambda remote, *_a, **_kw: {**remote, "path": "/correct.png"})
    fallback = archive.archive_index_and_figure(pending, str(tmp_path))
    assert fallback["image"]["fallback"] == "title_card"
    assert "replaced_figure_reason" not in fallback["image"]
    [retry] = archive.retry_asset_records(tmp_path, skip_replaced_figures=True)
    corrected = archive.archive_index_and_figure(retry, str(tmp_path))
    assert corrected["image"]["url"] == "https://publisher.test/figure.png"
