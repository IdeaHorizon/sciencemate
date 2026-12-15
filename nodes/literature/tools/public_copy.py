"""Resolve a paper from a supplied public author/repository page or PDF."""
from __future__ import annotations

import hashlib
import ipaddress
import re
import socket
import unicodedata
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from core.kb_history import atomic_write
from shared.contrib.literature_identity import normalize_doi


def _words(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


class _PublicationLinks(HTMLParser):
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
        if tag in {"li", "p", "tr", "br", "article", "dd"}:
            self._flush()
        if tag == "a":
            self.anchor = (dict(attrs).get("href") or "", [])

    def handle_data(self, data):
        self.text.append(data)
        if self.anchor:
            self.anchor[1].append(data)

    def handle_endtag(self, tag):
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


def fetch_public(url):
    # Connect to the validated IP, retaining the original hostname for TLS and Host.
    with httpx.Client(trust_env=False, timeout=12) as client:
        for _ in range(5):
            u = httpx.URL(url)
            if u.scheme != "https" or not u.host or u.userinfo or u.port not in (None, 443):
                raise ValueError("not_public_https")
            addresses = [ipaddress.ip_address(row[4][0]) for row in
                         socket.getaddrinfo(u.host, 443, type=socket.SOCK_STREAM)]
            if not addresses or any(not ip.is_global or ip.is_multicast for ip in addresses):
                raise ValueError("non_public_host")
            with client.stream("GET", u.copy_with(host=str(addresses[0])),
                               headers={"Host": u.netloc.decode(), "Accept-Encoding": "identity"},
                               extensions={"sni_hostname": u.raw_host.decode()}) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers["location"])
                    continue
                response.raise_for_status()
                data = bytearray()
                for chunk in response.iter_bytes(65536):
                    data.extend(chunk)
                    if len(data) > 24 * 1024 * 1024:
                        raise ValueError("document_too_large")
                return url, bytes(data)
    raise ValueError("too_many_redirects")


def verify_copy(data, title, doi, output_dir):
    import fitz
    with fitz.open(stream=data, filetype="pdf") as pdf:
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
        identifiers.update("10.48550/arxiv." + match.casefold() for match in
                           re.findall(r"\barxiv\s*:\s*(\d{4}\.\d{4,5})(?:v\d+)?\b", first, re.I))
        if doi and normalize_doi(doi) not in identifiers:
            raise ValueError("doi_not_confirmed_on_first_page")
        text = "\n".join(page.get_text() for page in pdf)
        if len(pdf) < 2 or len(text.strip()) <= 500:
            raise ValueError("insufficient_body_text")
    path = Path(output_dir) / ("public-" + hashlib.sha256(data).hexdigest() + ".pdf")
    atomic_write(path, data)
    return str(path), text


def find_public_copy(paper, urls, output_dir):
    queue = [(url, True) for url in dict.fromkeys(u for u in urls if isinstance(u, str) and u)][:5]
    visited, attempts = set(), []
    while queue and len(visited) < 12:
        url, landing = queue.pop(0)
        if url in visited:
            continue
        visited.add(url)
        attempt = {"url": url}
        attempts.append(attempt)
        try:
            resolved, data = fetch_public(url)
            attempt["resolved_url"] = resolved
            if data.startswith(b"%PDF-"):
                path, text = verify_copy(data, paper.title, getattr(paper, "doi", ""), output_dir)
                attempt["outcome"] = "identity_matched"
                return {"pdf_path": path, "text": text, "source": "public_copy",
                        "fulltext_url": resolved, "public_copy_attempts": attempts}
            html = data[:2_000_000].decode("utf-8", "replace")
            if re.search(r"performing security verification|verify you are human|checking your browser", html, re.I):
                attempt["outcome"] = "verification_page"
                continue
            links = list(_PublicationLinks().candidates(html, resolved, paper.title)) if landing else []
            queue[:0] = [(link, False) for link in links[:4]]
            attempt["outcome"] = "matching_links" if links else "no_matching_copy"
        except (ImportError, ValueError, RuntimeError, OSError, httpx.HTTPError, KeyError) as exc:
            attempt["outcome"] = "http_" + str(exc.response.status_code) if isinstance(exc, httpx.HTTPStatusError) else (
                str(exc)[:120] if isinstance(exc, ValueError) else type(exc).__name__)
    return {"public_copy_attempts": attempts}
