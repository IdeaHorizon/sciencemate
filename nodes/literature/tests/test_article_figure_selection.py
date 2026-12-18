import json
import time

import httpx
import pytest

from nodes.literature.tools import paper_images as images


DOI = '10.1007/s10994-025-06955-2'
ARTICLE = 'https://publisher.test/article'
FIGURE = ('https://media.springernature.com/lw685/springer-static/image/'
          'art%3A10.1007%2Fs10994-025-06955-2/MediaObjects/10994_2025_6955_Fig1_HTML.png')
FULL = FIGURE.replace('/lw685/', '/full/')
OTHER = ('https://media.springernature.com/w215h120/springer-static/image/'
         'art%3A10.1038%2Fs41540-021-00189-3/MediaObjects/41540_2021_189_Fig1_HTML.png')
PNG = b'\x89PNG\r\n\x1a\n' + b'p' * 300


def mock_requests(monkeypatch, handle):
    real_client = httpx.Client
    monkeypatch.setattr(images.httpx, 'Client',
                        lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw))


@pytest.mark.parametrize(('full_status', 'expected'), [(200, FULL), (404, FIGURE)])
def test_replace_other_paper_cached_thumbnail_with_verified_article_figure(
    tmp_path, monkeypatch, full_status, expected
):
    cache = tmp_path / 'image_urls.json'
    cache.write_text(json.dumps({DOI: {'url': OTHER, 'ts': time.time()}}))
    html = f'''
        <div class="c-article-recommendations-list"><article><picture>
          <img src="{OTHER}" alt="Fig. 1"></picture></article></div>
        <main><figure><picture>
          <source type="image/webp" srcset="{FIGURE}?as=webp"><img src="{FIGURE}" alt="Fig. 1">
        </picture></figure></main>'''
    calls = []

    def handle(request):
        calls.append(str(request.url))
        if request.url.host == 'api.crossref.org':
            return httpx.Response(200, json={'message': {}})
        if str(request.url) == ARTICLE:
            return httpx.Response(200, headers={'content-type': 'text/html'}, text=html)
        if str(request.url) in {FULL, FIGURE}:
            return httpx.Response(full_status if str(request.url) == FULL else 200,
                                  headers={'content-type': 'image/png'}, content=PNG)
        raise AssertionError(request.url)

    mock_requests(monkeypatch, handle)
    result = images.fetch_paper_image_url({'doi': DOI, 'url': ARTICLE}, str(tmp_path))
    assert result['url'] == expected
    assert json.loads(cache.read_text())[DOI]['url'] == expected
    assert calls[2:] == ([FULL] if full_status == 200 else [FULL, FIGURE])


def test_article_markup_and_resolution_order_across_publishers():
    html = '''
        <img alt="Fig. 2" src="/other-labelled.png">
        <meta property="og:image" content="/metadata.jpg">
        <img src="/plausible_fig1.png">
        <aside aria-label="Related articles"><figure><img src="/wrong.png"></figure></aside>
        <div class="recommendations"><article><img src="/rec-fig1.png"></article></div>
        <main><figure><picture>
          <source srcset="/small.png 320w, /large.png 1600w"><img src="/preview.png">
        </picture></figure></main>
        <figure><a href="/full.jpeg"><img src="/preview2.jpg"></a></figure>
        <figure><img data-full-src="https://unrelated.test/new.png" src="/preview3.png"></figure>
    '''
    groups, _ = images._article_image_candidates(html, ARTICLE, DOI)
    paths = [[url.removeprefix('https://publisher.test') for url in group] for group in groups]
    assert paths == [['/large.png', '/preview.png'], ['/full.jpeg', '/preview2.jpg'],
                     ['/preview3.png'], ['/other-labelled.png'], ['/metadata.jpg'], ['/plausible_fig1.png']]


def test_foreign_figure_is_rejected_even_when_not_in_a_marked_sidebar():
    assert images._article_image_candidates(f'<figure><img src="{OTHER}"></figure>', ARTICLE, DOI)[0] == []
    assert images._article_image_candidates(
        f'<figure><img src="{OTHER}"></figure>', ARTICLE, '10.1038/s41540-021-00189-3'
    )[0] == [[OTHER.replace('/w215h120/', '/full/'), OTHER]]


def test_all_eight_distinct_figures_have_a_chance_when_high_resolution_is_unavailable(tmp_path, monkeypatch):
    html = ''.join(f'<figure><img srcset="/high{i}.png 1200w" src="/low{i}.png"></figure>'
                   for i in range(8))

    def handle(request):
        if str(request.url) == ARTICLE:
            return httpx.Response(200, headers={'content-type': 'text/html'}, text=html)
        if request.url.path == '/low7.png':
            return httpx.Response(200, headers={'content-type': 'image/png'}, content=PNG)
        return httpx.Response(404)

    mock_requests(monkeypatch, handle)
    result = images.fetch_paper_image_url({'url': ARTICLE}, str(tmp_path))
    assert result['url'] == 'https://publisher.test/low7.png'


def test_redirect_to_foreign_figure_is_rejected_during_lookup_and_download(tmp_path, monkeypatch):
    def handle(request):
        if request.url.host == 'api.crossref.org':
            return httpx.Response(200, json={'message': {}})
        if str(request.url) == ARTICLE:
            return httpx.Response(404)
        if str(request.url) == OTHER:
            return httpx.Response(200, headers={'content-type': 'image/png'}, content=PNG)
        return httpx.Response(302, headers={'location': OTHER})

    mock_requests(monkeypatch, handle)
    url = 'https://publisher.test/figure.png'
    paper = {'doi': DOI, 'url': ARTICLE, 'image_url': url}
    result = images.fetch_paper_image_url(paper, str(tmp_path))
    assert result['status'] == 'unavailable'
    assert 'foreign_article_image' in result['failure_reasons']
    result = images.materialize_image_url({'url': url}, str(tmp_path), paper)
    assert result['reason'] == 'foreign_article_image'
    assert not (tmp_path / 'images').exists()


def test_landing_page_metadata_identifies_owner_for_a_record_without_a_doi():
    html = (f'<head><meta name="citation_doi" content="{DOI}"></head>'
            f'<figure><img src="{OTHER}"></figure><figure><img src="{FIGURE}"></figure>')
    groups, owner = images._article_image_candidates(html, ARTICLE)
    assert owner == DOI
    assert groups == [[FULL, FIGURE]]


def test_publisher_furniture_is_not_promoted_through_social_metadata():
    html = '''
      <head><meta property="og:image" content="/public/817.png"></head>
      <header role="banner"><img src="/public/817.png" alt="Article image"></header>
      <aside class="sponsors"><figure><img src="/public/719.png"></figure></aside>
      <div class="ad-slot"><img src="/fig1.png"></div>
      <picture class="detailBanner__picture"><img src="/banner-fig2.png"></picture>
      <div id="download-app"><figure><img src="/code.png"></figure></div>
      <footer><figure><img src="/static/base/1.0.1/images/funders/simons-foundation.png"></figure></footer>'''
    assert images._article_image_candidates(html, ARTICLE)[0] == []
    # A QR code or banner can itself be the subject of a paper about funders.
    html += '''<article><section id="funders"><figure>
      <img src="/figures/sponsor_qr_banner.png" alt="Figure 1. Survey of funding bodies">
      </figure></section></article>'''
    assert images._article_image_candidates(html, ARTICLE)[0] == [
        ['https://publisher.test/figures/sponsor_qr_banner.png']
    ]


def test_toc_graphic_on_a_conference_abstract_page():
    html = '''
      <head><meta property="og:image:url" content="/img/19281.png">
      <meta property="og:image:alt" content="nanoGe icon">
      <meta name="twitter:image" content="/img/19281.png"></head>
      <a href="/conference"><div class="img-wrapper-event"><img src="/static/events/8281"></div></a>
      <div id="abst-toc" class="img-wrapper"><img src="/static/abstracts/ba122"></div>'''
    assert images._image_urls_from_html(html, ARTICLE) == ['https://publisher.test/static/abstracts/ba122']


def test_archived_bad_hash_invalidates_opaque_cached_url_and_candidate(tmp_path, monkeypatch):
    opaque = 'https://publisher.test/image/02901'
    sponsor_sha = '664c4085fc1111ba14efbc65c3b09ed81190509c81954afe321bbe495e8f270f'
    (tmp_path / 'index.json').write_text(json.dumps({'image': {'url': opaque, 'sha256': sponsor_sha}}))
    cache = tmp_path / 'image_urls.json'
    cache.write_text(json.dumps({ARTICLE: {'url': opaque, 'ts': time.time()}}))
    requested = []

    def handle(request):
        requested.append(str(request.url))
        if str(request.url) == ARTICLE:
            return httpx.Response(200, headers={'content-type': 'text/html'}, text=f'''
                <figure><img src="{opaque}"></figure><figure><img src="/experiment.png"></figure>''')
        return httpx.Response(200, headers={'content-type': 'image/png'}, content=PNG)

    mock_requests(monkeypatch, handle)
    result = images.fetch_paper_image_url({'url': ARTICLE, 'image_url': opaque}, str(tmp_path))
    assert result['url'] == 'https://publisher.test/experiment.png'
    assert requested == [ARTICLE, result['url']]
    assert json.loads(cache.read_text())[ARTICLE]['url'] == result['url']


@pytest.mark.parametrize('partial', [False, True])
def test_known_image_bytes_are_rejected_but_an_unrelated_same_size_image_can_win(tmp_path, monkeypatch, partial):
    import hashlib
    from shared.contrib import paper_image_policy as policy

    # Both images have the byte length of a known site asset. Only the digest decides.
    size = 9335
    bad = PNG.ljust(size, b'x')
    good = PNG.ljust(size, b'y')
    monkeypatch.setitem(policy.KNOWN_UI_IMAGE_HASHES, hashlib.sha256(bad).hexdigest(), 'website_brand_asset')
    calls = []

    def handle(request):
        if str(request.url) == ARTICLE:
            return httpx.Response(200, headers={'content-type': 'text/html'}, text='''
                <figure><img src="/opaque1"></figure><figure><img src="/opaque2"></figure>''')
        data = bad if request.url.path == '/opaque1' else good
        byte_range = request.headers['Range']
        calls.append((request.url.path, byte_range))
        if partial:
            count = int(byte_range.rsplit('-', 1)[1]) + 1
            return httpx.Response(206, headers={
                'content-type': 'image/png', 'content-range': f'bytes 0-{count-1}/{size}',
            }, content=data[:count])
        return httpx.Response(200, headers={'content-type': 'image/png'}, content=data)

    mock_requests(monkeypatch, handle)
    result = images.fetch_paper_image_url({'url': ARTICLE}, str(tmp_path))
    assert result['url'] == 'https://publisher.test/opaque2'
    ranges = ['bytes=0-4095', f'bytes=0-{size-1}'] if partial else ['bytes=0-4095']
    assert calls == [(path, byte_range) for path in ['/opaque1', '/opaque2'] for byte_range in ranges]
