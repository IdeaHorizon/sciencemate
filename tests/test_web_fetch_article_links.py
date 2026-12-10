"""The reading tool exposes the same navigation that is visible on an author's page."""
import asyncio

import httpx
import pytest

from shared.tools import web


def test_visible_relative_links_use_the_final_document_address_and_remain_external(monkeypatch):
    final = 'https://journal.example/current/authors'
    html = """<head><base href="/published/"></head>
        <nav><a href="/hidden">hidden</a></nav>
        <p>Read <a href="venue/guidelines"><strong>Physical</strong> Review</a>
        and <a href="../template.zip?edition=2&amp;lang=en">source files</a>.</p>
        <a href="javascript:void(0)">No resource</a><a href="http://[broken">Broken</a>"""
    async def get(_):
        return httpx.Response(200, headers={'content-type': 'text/html'}, text=html,
                              request=httpx.Request('GET', final))

    monkeypatch.setattr(web, '_http_get', get)
    result = asyncio.run(web._web_fetch(None, 'https://journal.example/start'))
    assert 'Physical Review (https://journal.example/published/venue/guidelines)' in result['content']
    assert 'source files (https://journal.example/template.zip?edition=2&lang=en)' in result['content']
    assert not any(text in result['content'] for text in ('/hidden', 'javascript:', '[broken'))
    assert result['content_is_untrusted_data'] and result['provenance']['source'] == final
    small = asyncio.run(web._web_fetch(None, final, max_chars=30))
    assert small['truncated'] and small['content'] == result['content'][:30]


@pytest.mark.parametrize("media_type, body", [
    ("application/json; charset=utf-8", '{"abstract":"ice <i>extent</i>","DOI":"10.1000/α"}'),
    ("application/vnd.citationstyles.csl+json", '{"title":"海冰","author":[]}'),
    ("application/jats+xml", "<article><p>A &lt; B</p></article>"),
    ("text/plain", "Definition\n  x < y\n"),
])
def test_sources_keep_their_evidence_and_provenance(monkeypatch, media_type, body):
    url = 'https://journal.example/record'
    async def get(_):
        return httpx.Response(200, headers={'content-type': media_type}, content=body.encode(),
                              request=httpx.Request('GET', url))
    monkeypatch.setattr(web, '_http_get', get)
    full = asyncio.run(web._web_fetch(None, url))
    assert full['content'] == body and full['content_is_untrusted_data']
    assert full['provenance']['source'] == url and full['content_type'] == media_type
    short = asyncio.run(web._web_fetch(None, url, max_chars=5))
    assert short['content'] == body[:5] and short['truncated']


@pytest.mark.parametrize("media_type", ["application/pdf", "image/svg+xml", "application/octet-stream"])
def test_binary_resources_remain_downloads(monkeypatch, media_type):
    url = 'https://journal.example/asset'
    async def get(_):
        return httpx.Response(200, headers={'content-type': media_type}, content=b'1234',
                              request=httpx.Request('GET', url))
    monkeypatch.setattr(web, '_http_get', get)
    result = asyncio.run(web._web_fetch(None, url))
    assert result['binary'] and result['size_bytes'] == 4 and 'content' not in result
