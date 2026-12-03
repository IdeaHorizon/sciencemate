"""The reading tool exposes the same navigation that is visible on an author's page."""
import asyncio

import httpx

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
