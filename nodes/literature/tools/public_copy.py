"""Resolve a paper from a supplied public author/repository page or PDF."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import socket
import ssl
import time
import unicodedata
from functools import partial
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.request import getproxies, proxy_bypass

import anyio
import httpx
from anyio.from_thread import start_blocking_portal

from core.kb_history import atomic_write
from shared.contrib.literature_identity import ARXIV_DOI, arxiv_reference, content_key, normalize_doi
from .reference_metadata import _ArticleMeta


def _words(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


class _PublicationLinks(_ArticleMeta):
    """Keep PDF links with their own bibliography entry, including relative links."""

    def __init__(self):
        super().__init__()
        self.entries = []
        self.text = []
        self.links = []
        self.anchor = None

    def _flush(self):
        if self.links:
            self.entries.append((" ".join(self.text), self.links))
        self.text, self.links = [], []

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if tag in {"li", "p", "tr", "br", "article", "dd"}:
            self._flush()
        if tag == "a":
            self.anchor = (dict(attrs).get("href") or "", [])

    def handle_data(self, data):
        self.text.append(data)
        if self.anchor:
            self.anchor[1].append(data)

    def handle_endtag(self, tag):
        super().handle_endtag(tag)
        if tag == "a" and self.anchor:
            href, parts = self.anchor
            self.links.append((href, " ".join(parts)))
            self.anchor = None
        if tag in {"li", "p", "tr", "article", "dd"}:
            self._flush()

    def candidates(self, html, base, title):
        self.feed(html)
        self.close()
        self._flush()
        wanted = _words(title)
        for context, links in self.entries:
            if not wanted or wanted not in _words(context):
                continue
            for href, label in links:
                if href and (wanted in _words(label) or "pdf" in label.lower()
                             or urlsplit(href).path.lower().endswith(".pdf")):
                    yield urljoin(base, href)

    def cited_pdf(self, base, title, doi):
        """A single article's citation tags may supply the DOI omitted in its PDF."""
        if (not doi or self.dois != {normalize_doi(doi)} or len(self.pdf_urls) != 1
                or {_words(value) for value in self.titles} != {_words(title)}):
            return None
        link = urljoin(base, next(iter(self.pdf_urls)))
        if urlsplit(link).netloc == urlsplit(base).netloc:
            return link
        return None


DOWNLOAD_SECONDS = 45
MAX_BYTES = 24 * 1024 * 1024


class _OriginTLS(ssl.SSLContext):
    """CONNECT to the validated IP while verifying the original HTTPS hostname."""

    def wrap_bio(self, incoming, outgoing, server_side=False, server_hostname=None, session=None):
        # HTTPX uses the numeric CONNECT target as its TLS name on the proxy
        # path. This context belongs only to the origin; the proxy has its own.
        return super().wrap_bio(incoming, outgoing, server_side, self.origin, session)


def evidence_url(url):
    """Keep temporary access parameters and credentials out of evidence records."""
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or parts.username is not None:
            return ""
        return parts._replace(query="", fragment="").geturl()
    except ValueError:
        return ""


async def _download(url, routes, deadline):
    for _ in range(5):
        target = httpx.URL(url)
        if target.scheme != "https" or not target.host or target.userinfo or target.port not in (None, 443):
            raise ValueError("not_public_https")
        resolve = partial(socket.getaddrinfo, target.host, 443, type=socket.SOCK_STREAM)
        rows = await anyio.to_thread.run_sync(resolve, abandon_on_cancel=True)
        addresses = list(dict.fromkeys(ipaddress.ip_address(row[4][0]) for row in rows))
        if not addresses or any(not ip.is_global or ip.is_multicast for ip in addresses):
            raise ValueError("non_public_host")
        proxies = getproxies()
        proxy = None if proxy_bypass(target.host) else proxies.get("https") or proxies.get("all")
        tls = _OriginTLS(ssl.PROTOCOL_TLS_CLIENT)
        tls.origin = target.raw_host.decode()
        tls.load_default_certs()
        async with httpx.AsyncClient(trust_env=False, verify=tls, proxy=proxy or None) as client:
            for index, address in enumerate(addresses):
                route = {"route": "proxy" if proxy else "direct", "address": str(address)}
                routes.append(route)
                # Leave time for another address when the first route stalls.
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                timeout = min(12, remaining / min(2, len(addresses) - index))
                try:
                    async with client.stream(
                        "GET", target.copy_with(host=str(address)), timeout=timeout,
                        headers={"Host": target.netloc.decode(), "Accept-Encoding": "identity"},
                        extensions={"sni_hostname": tls.origin},
                    ) as response:
                        if response.is_redirect:
                            url = urljoin(url, response.headers["location"])
                            route["outcome"] = "redirect"
                            break
                        if response.is_error:
                            route["outcome"] = f"http_{response.status_code}"
                        response.raise_for_status()
                        data = bytearray()
                        async for chunk in response.aiter_bytes(65536):
                            if len(data) + len(chunk) > MAX_BYTES:
                                raise ValueError("document_too_large")
                            data.extend(chunk)
                        route["outcome"] = "ok"
                        return url, bytes(data)
                except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                    route["outcome"] = type(exc).__name__
                    if index + 1 == len(addresses):
                        raise
    raise ValueError("too_many_redirects")


def fetch_public(url, *, routes=None, deadline=None):
    routes = [] if routes is None else routes
    deadline = time.monotonic() + DOWNLOAD_SECONDS if deadline is None else deadline

    async def fetch():
        try:
            with anyio.fail_after(max(0, deadline - time.monotonic())):
                return await _download(url, routes, deadline)
        except (OSError, httpx.HTTPError, ValueError) as exc:
            if routes:
                routes[-1].setdefault("outcome", type(exc).__name__)
            raise

    # The synchronous archiver is used both from worker threads and from the
    # node event loop. Keep its network deadline independent of that caller.
    with start_blocking_portal() as portal:
        return portal.call(fetch)


def verified_text(data, title, doi, *, linked_doi=False, arxiv_id="", observed=None):
    import fitz
    try:
        document = fitz.open(stream=data, filetype="pdf")
    except (RuntimeError, ValueError) as exc:
        raise ValueError("invalid_pdf") from exc
    with document as pdf:
        if not len(pdf):
            raise ValueError("empty_pdf")
        first = pdf[0].get_text()
        # A DOI from the bibliography cannot establish the identity of this paper.
        first = re.split(r"(?im)^\s*(?:references|bibliography)\s*$", first)[0]
        heading = re.split(r"(?im)^\s*abstract\b", first, maxsplit=1)[0]
        if not _words(title) or _words(title) not in _words(heading):
            raise ValueError("title_mismatch")
        identifiers = {normalize_doi(m.rstrip(".,;")) for m in
                       re.findall(r"10\.\d{4,9}/[^\s<>\x22]+", first, re.I)}
        # An arXiv stamp normally sits in the left margin. Inline citations
        # in the body cannot establish the identity of the downloaded file.
        stamps = re.findall(r"(?im)^\s*arxiv\s*:\s*([\w./-]+)", first)
        refs = [arxiv_reference({"arxiv_id": stamp.rstrip(".")}) for stamp in stamps]
        refs.extend(arxiv_reference({"doi": item}) for item in identifiers if item.startswith(ARXIV_DOI))
        expected = arxiv_reference({"arxiv_id": arxiv_id, "doi": doi})
        for ref in refs:
            if not ref.number:
                continue
            if expected.number and (ref.number != expected.number or
                                    (ref.version and expected.version and ref.version != expected.version)):
                raise ValueError("arxiv_id_mismatch")
            identifiers.update({ARXIV_DOI + ref.number, ARXIV_DOI + ref.identifier})
        if doi and normalize_doi(doi) not in identifiers and (identifiers or not linked_doi):
            raise ValueError("doi_not_confirmed_on_first_page")
        text = "\n".join(page.get_text() for page in pdf)
        if len(pdf) < 2 or len(text.strip()) <= 500:
            raise ValueError("insufficient_body_text")
        if observed is not None and expected.number:
            stamped = {r.identifier for r in refs if r.number == expected.number and r.version}
            if len(stamped) == 1:
                observed["verified_arxiv_id"] = stamped.pop()
    return text


def verify_copy(data, title, doi, output_dir, *, linked_doi=False, arxiv_id="", observed=None):
    text = verified_text(data, title, doi, linked_doi=linked_doi, arxiv_id=arxiv_id, observed=observed)
    path = Path(output_dir) / ("public-" + hashlib.sha256(data).hexdigest() + ".pdf")
    atomic_write(path, data)
    return str(path), text


def cached_verified_copy(paper, output_dir):
    """Reuse a verified copy from this paper's archive, including in a new run."""
    folder = Path(output_dir)
    if folder.name != "paper":
        return None
    try:
        record = json.loads((folder.parent / "index" / "index.json").read_text(encoding="utf-8"))
        if not isinstance(record, dict) or record.get("fulltext_status") != "downloaded":
            return None
        if content_key(record) != content_key(paper) or arxiv_reference(record).error:
            return None
        path = folder / Path(record.get("pdf_path") or "").name
        digest = record.get("pdf_sha256") or path.stem.removeprefix("public-")
        if (not re.fullmatch(r"[0-9a-f]{64}", digest) or path.suffix.lower() != ".pdf"
                or path.is_symlink() or path.stat().st_size > MAX_BYTES):
            return None
        data = path.read_bytes()
        if digest != hashlib.sha256(data).hexdigest():
            return None
        doi = normalize_doi(getattr(paper, "doi", ""))
        doi_source = evidence_url(record.get("doi_source") or "")
        url = evidence_url(record.get("fulltext_url") or "")
        linked = bool(doi_source and url and doi_source != url and doi == normalize_doi(record.get("doi")))
        observed = {}
        text = verified_text(data, getattr(paper, "title", ""), doi, linked_doi=linked,
                             arxiv_id=arxiv_reference(paper).identifier, observed=observed)
        return {**observed, "pdf_path": str(path), "text": text, "source": "cache", "attempted_strategies": ["cache"],
                "fulltext_url": url, "doi_source": doi_source, "pdf_sha256": digest}
    except (ImportError, ValueError, RuntimeError, OSError, TypeError):
        return None


def find_public_copy(paper, urls, output_dir, *, deadline=None):
    queue = [(url, True) for url in dict.fromkeys(u for u in urls if isinstance(u, str) and u)][:5]
    visited, attempts = set(), []
    doi = getattr(paper, "doi", "")
    doi_pages = {}
    pending = None
    limit = time.monotonic() + DOWNLOAD_SECONDS
    deadline = min(limit, deadline) if deadline is not None else limit
    while queue and len(visited) < 12:
        url, landing = queue.pop(0)
        if url in visited:
            continue
        visited.add(url)
        attempt = {"url": evidence_url(url), "routes": []}
        attempts.append(attempt)
        try:
            if time.monotonic() >= deadline:
                attempt["outcome"] = "download_budget_exhausted"
                break
            resolved, data = fetch_public(url, routes=attempt["routes"], deadline=deadline)
            attempt["resolved_url"] = evidence_url(resolved)
            if not data.startswith(b"%PDF-"):
                html = data[:2_000_000].decode("utf-8", "replace")
                if re.search(r"performing security verification|verify you are human|checking your browser", html, re.I):
                    attempt["outcome"] = "verification_page"
                    continue
                page = _PublicationLinks()
                links = list(page.candidates(html, resolved, paper.title)) if landing else []
                linked = page.cited_pdf(resolved, paper.title, doi)
                if linked:
                    doi_pages[linked] = attempt["resolved_url"]
                    links.insert(0, linked)
                queue[:0] = [(link, False) for link in links[:4]]
                attempt["outcome"] = "matching_links" if links else "no_matching_copy"
                if not pending or linked != pending[0]:
                    continue
                # The PDF may have preceded the article page. Recheck those
                # bytes against the new citation metadata without another GET.
                resolved, data, attempt = pending
                pending = None
            doi_page = doi_pages.get(resolved)
            try:
                observed = {}
                path, text = verify_copy(data, paper.title, doi, output_dir, linked_doi=bool(doi_page),
                                         arxiv_id=arxiv_reference(paper).identifier, observed=observed)
            except ValueError as exc:
                if str(exc) == "doi_not_confirmed_on_first_page" and not doi_page:
                    pending = (resolved, data, attempt)
                raise
            attempt["outcome"] = "identity_matched"
            return {**observed, "pdf_path": path, "text": text, "source": "public_copy",
                    "pdf_sha256": hashlib.sha256(data).hexdigest(),
                    "fulltext_url": attempt["resolved_url"], "public_copy_attempts": attempts,
                    "doi_source": doi_page or (attempt["resolved_url"] if doi else "")}
        except (ImportError, ValueError, RuntimeError, OSError, httpx.HTTPError, httpx.InvalidURL, KeyError) as exc:
            attempt["outcome"] = "http_" + str(exc.response.status_code) if isinstance(exc, httpx.HTTPStatusError) else (
                str(exc)[:120] if isinstance(exc, ValueError) else type(exc).__name__)
    return {"public_copy_attempts": attempts}
