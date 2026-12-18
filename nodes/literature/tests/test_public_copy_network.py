import socket
import ssl
import time

import anyio
import httpx
import pytest

from nodes.literature.tools import public_copy


@pytest.mark.parametrize("proxy", ["", "http://egress.example:8080"])
def test_retries_next_public_address_using_configured_route(monkeypatch, proxy):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kw: [
        (2, 1, 6, "", (ip, 443)) for ip in ("8.8.8.8", "8.8.8.8", "1.1.1.1")])
    monkeypatch.setattr(public_copy, "getproxies", lambda: {"https": proxy})
    monkeypatch.setattr(public_copy, "proxy_bypass", lambda host: False)
    original = httpx.AsyncClient
    requested = []

    def build(**kw):
        assert (kw["proxy"] or "") == proxy
        context = kw["verify"]
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        tls = context.wrap_bio(ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname="8.8.8.8")
        assert tls.server_hostname == "paper.example"

        def send(request):
            requested.append(request.url.host)
            assert request.headers["Host"] == "paper.example"
            if len(requested) == 1:
                raise httpx.ConnectTimeout("first address unavailable")
            return httpx.Response(200, content=b"public paper")
        return original(transport=httpx.MockTransport(send))

    monkeypatch.setattr(httpx, "AsyncClient", build)
    trace = []
    assert public_copy.fetch_public("https://paper.example/p", routes=trace)[1] == b"public paper"
    assert requested == ["8.8.8.8", "1.1.1.1"]
    assert [r["outcome"] for r in trace] == ["ConnectTimeout", "ok"]
    assert all(r["route"] == ("proxy" if proxy else "direct") for r in trace)


@pytest.mark.parametrize("failure", ["redirect", "403", "oversize", "timeout"])
def test_public_copy_keeps_network_boundaries(monkeypatch, failure):
    def resolve(host, *args, **kwargs):
        ips = ["127.0.0.1"] if host == "private.example" else ["8.8.8.8", "1.1.1.1"]
        return [(2, 1, 6, "", (ip, 443)) for ip in ips]

    requested = []
    original = httpx.AsyncClient

    async def send(request):
        requested.append(request.url.host)
        if failure == "redirect":
            return httpx.Response(302, headers={"location": "https://private.example/p"})
        if failure == "403":
            return httpx.Response(403)
        if failure == "timeout":
            await anyio.sleep(5)
        return httpx.Response(200, content=b"longer than allowed")

    def build(**kwargs):
        assert kwargs["proxy"] is None
        return original(transport=httpx.MockTransport(send))

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(public_copy, "getproxies", lambda: {"https": "http://egress.example:8080"})
    monkeypatch.setattr(public_copy, "proxy_bypass", lambda host: host == "paper.example")
    monkeypatch.setattr(public_copy, "MAX_BYTES", 5)
    monkeypatch.setattr(httpx, "AsyncClient", build)
    routes = []
    start = time.monotonic()
    if failure == "timeout":
        with pytest.raises(TimeoutError):
            public_copy.fetch_public("https://paper.example/p", routes=routes, deadline=start + 0.5)
        assert time.monotonic() - start < 3
        assert routes[-1]["outcome"] == "TimeoutError"
    elif failure == "403":
        with pytest.raises(httpx.HTTPStatusError):
            public_copy.fetch_public("https://paper.example/p", routes=routes)
        assert routes[-1]["outcome"] == "http_403"
    else:
        message = "non_public_host" if failure == "redirect" else "document_too_large"
        with pytest.raises(ValueError, match=message):
            public_copy.fetch_public("https://paper.example/p", routes=routes)
    assert requested == ["8.8.8.8"]
