"""Public reference facts for consumers; no scientific or writing verdict.

DOIs use the deposited work or registrar content negotiation. arXiv records use the article page or the same
Atom parser as Literature search. A reachable URL alone proves no title,
authorship, or support for a scientific claim.
"""
from __future__ import annotations

import html
import re
import unicodedata
from difflib import SequenceMatcher
from html.parser import HTMLParser
from urllib.parse import quote, urlsplit
from xml.etree.ElementTree import ParseError

import httpx
from shared.contrib.literature_identity import normalize_doi, normalize_title


def _text(value: str) -> str:
    value = html.unescape(value)
    value = re.sub(r"\\[a-zA-Z]+", "", value)
    return "".join(c.casefold() for c in unicodedata.normalize("NFKD", value)
                   if c.isalnum())


# Common Latin letters that Unicode NFKD leaves distinct. This fallback
# identifies a plausible romanization, never a confirmed author identity.
_LATIN_FALLBACK = str.maketrans({"ı": "i", "ł": "l", "ø": "o", "đ": "d", "ð": "d",
                                "þ": "th", "æ": "ae", "œ": "oe"})


def _title(value: str) -> str:
    # Formatting markup can split a word inside a deposited title. Preserve
    # literal comparison operators and the adjoining characters.
    plain = html.unescape(re.sub(r"</?(?:[A-Za-z][\w.-]*:)?[A-Za-z][\w.-]*(?:\s+[^<>]*)?\s*/?>", "", value))
    # Compare actual symbols across typeset article records and editable BibTeX.
    # Unknown commands retain their identity (e.g. two different named models).
    if "\\" in plain:
        from matplotlib.mathtext import get_unicode_index

        def render_command(match):
            command = match.group(1)
            if command in {"emph", "textrm", "textit", "textbf", "textnormal"}:
                return ""
            try:
                return chr(get_unicode_index(command))
            except ValueError:
                return match.group()

        plain = re.sub(r"\\([A-Za-z]+)", render_command, plain)
    plain = re.sub(r"(?<!\\)\$(?!\s)([^$\n]+?)(?<![\s\\])\$", r"\1", plain)
    plain = plain.replace(r"\(", "").replace(r"\)", "").replace("{", "").replace("}", "")
    return normalize_title(plain)


def _authors(value: str) -> list[str]:
    """BibTeX's 'and' separator does not split a braced organization name."""
    parts, start, depth = [], 0, 0
    for match in re.finditer(r"[{}]|\s+and\s+", value):
        token = match.group()
        if token == "{":
            depth += 1
        elif token == "}":
            depth -= 1
        elif not depth:
            parts.append(value[start:match.start()].strip())
            start = match.end()
    return parts + [value[start:].strip()]


def compare_reference_metadata(fields: dict, metadata: dict) -> dict:
    """One conservative identity comparison for Writing and Literature audit.

    Exact normalized titles match. The existing Literature distance threshold
    detects clearly unrelated titles; close variants stay unknown. Incomplete
    or abbreviated author lists never acquire a complete-authorship stamp.
    """
    comparisons = {}
    if fields.get("title"):
        supplied, actual = _title(fields["title"]), _title(metadata.get("title") or "")
        comparisons["title"] = ("unavailable" if not actual else "match" if supplied == actual else
                                "mismatch" if SequenceMatcher(None, supplied, actual).ratio() < 0.78
                                else "unavailable")
    if fields.get("author"):
        supplied = _authors(fields["author"])
        actual = metadata.get("families") or []
        partial = bool(supplied and supplied[-1] == "others")
        if partial:
            supplied.pop()
        author_checks = []
        given_names = metadata.get("given_names") or []
        for index, (written, family) in enumerate(zip(supplied, actual)):
            first = None
            # In "Family, Given" the first initial is unambiguous. Suffixes,
            # corporate names and other orderings retain the family-only comparison.
            if written.count(",") == 1 and not written.lstrip().startswith("{"):
                written, first = written.split(",", 1)
            elif "," in written:
                written = written.split(",", 1)[0]
            if first and index < len(given_names):
                initial, reference = _text(first)[:1], _text(given_names[index] or "")[:1]
                if initial.isascii() and reference.isascii() and initial.isalpha() and reference.isalpha() and initial != reference:
                    author_checks.append("mismatch")
                    continue
            w, f = _text(written), _text(family)
            if not (w and f):
                author_checks.append("unavailable")
            elif w.endswith(f):
                author_checks.append("match")
            elif f.endswith(w) or w.translate(_LATIN_FALLBACK).endswith(f.translate(_LATIN_FALLBACK)):
                author_checks.append("unavailable")
            else:
                author_checks.append("mismatch")
        if "mismatch" in author_checks:
            comparisons["author"] = "mismatch"
        elif partial or len(supplied) != len(actual) or not author_checks or "unavailable" in author_checks:
            comparisons["author"] = "unavailable"
        else:
            comparisons["author"] = "match"
    status = ("mismatch" if "mismatch" in comparisons.values() else
              "unavailable" if not comparisons or "unavailable" in comparisons.values() else "resolved")
    return {"status": status, "metadata": metadata, "comparisons": comparisons}


def _published_given(name: str) -> str:
    if name.count(",") == 1:
        return name.split(",", 1)[1].strip()
    parts = name.split()
    return parts[0] if len(parts) > 1 else ""


class _ArticleMeta(HTMLParser):
    """Read the publisher's article-level citation tags from the document head."""
    def __init__(self):
        super().__init__()
        self.in_head = False
        self.titles = []
        self.authors = []
        self.arxiv_ids = set()
        self.dois = set()
        self.pdf_urls = set()

    def handle_starttag(self, tag, attrs):
        if tag == "head":
            self.in_head = True
        elif tag == "body":
            self.in_head = False
        elif self.in_head and tag == "meta":
            fields = dict(attrs)
            key = (fields.get("name") or "").lower()
            value = (fields.get("content") or "").strip()
            if value and key == "citation_title":
                self.titles.append(value)
            elif value and key == "citation_author":
                self.authors.append(value)
            elif value and key == "citation_arxiv_id":
                self.arxiv_ids.add(value)
            elif value and key == "citation_doi":
                self.dois.add(normalize_doi(value))
            elif value and key == "citation_pdf_url":
                self.pdf_urls.add(value)

    def handle_endtag(self, tag):
        if tag == "head":
            self.in_head = False

    def metadata(self):
        if len(set(self.titles)) != 1:
            return None
        families = [name.split(",", 1)[0].strip() if "," in name else name.split()[-1]
                    for name in self.authors]
        return {"title": self.titles[0], "families": families,
                "given_names": [_published_given(name) for name in self.authors],
                "authors_as_published": self.authors, "source": "citation_meta_tags"}


async def _arxiv_article(client, identifier, fields, headers):
    """Read the requested official publication and retain the observation if Atom is needed."""
    url = "https://arxiv.org/abs/" + quote(identifier, safe="/")
    observation = {"url": url}
    try:
        response = await client.get(url, headers=headers)
        observation.update(http_status=response.status_code, response_url=str(response.url))
        if response.url.host != "arxiv.org" or response.url.path != "/abs/" + identifier:
            return observation
        if response.status_code == 429:
            return {"status": "unavailable", **observation}
        if response.status_code in (404, 410):
            return {"status": "invalid", **observation}
        if response.is_success:
            page = _ArticleMeta()
            page.feed(response.text)
            metadata = page.metadata()
            # arXiv serves base identifiers in versioned pages' citation tags.
            # The bound response URL above preserves the requested version.
            base = re.sub(r"v[0-9]+$", "", identifier)
            if metadata and page.arxiv_ids in ({identifier}, {base}):
                comparison = compare_reference_metadata(fields, metadata)
                if comparison["status"] != "unavailable":
                    return {**observation, **comparison}
                observation.update(metadata=metadata, comparisons=comparison["comparisons"])
    except httpx.HTTPError as exc:
        observation["reason"] = type(exc).__name__
    return observation


async def _registry_doi(client, identifier, fields, headers):
    """Read the deposited work. An absent Crossref record can belong to another registrar."""
    url = "https://api.crossref.org/works/" + quote(identifier, safe="/")
    response = await client.get(url, headers=headers)
    receipt = {"response_url": str(response.url), "http_status": response.status_code,
               "metadata_provider": "Crossref Works", "claim_support": "not_assessed"}
    if response.status_code in (404, 410):
        return None
    if not response.is_success:
        if response.status_code == 429:
            receipt["retry_after"] = response.headers.get("retry-after")
        return {**receipt, "status": "unavailable"}
    item = response.json().get("message")
    if not isinstance(item, dict) or not item.get("DOI"):
        return {**receipt, "status": "unavailable", "reason": "missing deposited work identity"}
    authors = item.get("author") or []
    titles = item.get("title") or []
    metadata = {"doi": item["DOI"], "title": titles[0] if isinstance(titles, list) and titles else "",
                "families": [a.get("family") or a.get("name") or "" for a in authors],
                "given_names": [a.get("given") or "" for a in authors]}
    if normalize_doi(metadata["doi"]) != identifier:
        return {**receipt, "status": "mismatch", "metadata": metadata, "comparisons": {"doi": "mismatch"}}
    return {**receipt, **compare_reference_metadata(fields, metadata)}


async def resolve_reference(kind: str, identifier: str, fields: dict) -> dict:
    """Return resolved/unavailable/invalid/mismatch plus the observed evidence.

    Missing metadata stays unknown. Nothing here decides whether a draft may be
    delivered, or whether a publication supports the sentence that cites it.
    """
    fact = {"status": "unavailable", "kind": kind, "identifier": identifier,
            "scope": "identifier" if kind == "url" else "bibliographic_identity"}
    if not identifier:
        return {**fact, "status": "invalid", "reason": "missing identifier"}
    if kind == "doi":
        identifier = normalize_doi(identifier)
        if not re.fullmatch(r"10\.\d{4,9}/\S+", identifier):
            return {**fact, "status": "invalid", "reason": "malformed DOI"}
        url = "https://doi.org/" + quote(identifier, safe="/")
    elif kind == "arxiv":
        identifier = re.sub(r"^arxiv:\s*", "", identifier.strip(), flags=re.I)
        if not re.fullmatch(r"(?:[a-zA-Z][a-zA-Z.-]*/[0-9]{7}|[0-9]{4}\.[0-9]{4,5})(?:v[1-9][0-9]*)?", identifier):
            return {**fact, "status": "invalid", "reason": "malformed arXiv identifier"}
        url = "https://export.arxiv.org/api/query?id_list=" + quote(identifier, safe="")
    elif kind == "url":
        try:
            parts = urlsplit(identifier)
            if parts.scheme not in ("http", "https") or not parts.netloc:
                raise ValueError("unsupported URL")
            httpx.URL(identifier)
        except (ValueError, httpx.InvalidURL):
            return {**fact, "status": "invalid", "reason": "malformed URL"}
        url = identifier
    else:
        return {**fact, "status": "invalid", "reason": "unsupported or malformed identifier"}
    fact["url"] = url
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=12.0) as client:
            headers = {"User-Agent": "harness-literature/1.0"}
            if kind == "arxiv":
                observation = await _arxiv_article(client, identifier, fields, headers)
                if "status" in observation:
                    return {**fact, **observation, "claim_support": "not_assessed"}
                fact["article_lookup"] = observation
            if kind == "doi":
                registered = await _registry_doi(client, identifier, fields, headers)
                if registered is not None:
                    return {**fact, **registered}
                headers["Accept"] = "application/vnd.citationstyles.csl+json"
            response = await client.get(url, headers=headers)
            fact["http_status"] = response.status_code
            fact["response_url"] = str(response.url)
            if response.status_code in (404, 410):
                # A publisher's broken landing page is not an absent DOI.
                invalid = kind != "doi" or response.url.host in ("doi.org", "dx.doi.org")
                return {**fact, "status": "invalid" if invalid else "unavailable"}
            if not 200 <= response.status_code < 300:
                return fact
            if kind == "url":
                if fields and "html" in response.headers.get("content-type", "").lower():
                    parser = _ArticleMeta()
                    parser.feed(response.text[:512_000])
                    metadata = parser.metadata()
                    if metadata:
                        return {**fact, **compare_reference_metadata(fields, metadata),
                                "scope": "bibliographic_identity", "claim_support": "not_assessed"}
                return {**fact, "status": "resolved", "metadata_comparison": "not_performed",
                        "claim_support": "not_assessed"}
            if kind == "doi":
                item = response.json()
                metadata = {"title": item.get("title") or "",
                            "families": [a.get("family") or a.get("literal") or "" for a in item.get("author", [])],
                            "given_names": [a.get("given") or "" for a in item.get("author", [])],
                            "doi": item.get("DOI", "")}
                if metadata["doi"] and normalize_doi(metadata["doi"]) != identifier:
                    return {**fact, "status": "mismatch", "metadata": metadata,
                            "comparisons": {"doi": "mismatch"}}
            else:
                from .search_engines import ArxivSearch
                papers = ArxivSearch(client)._parse(response.text)
                papers = [p for p in papers if p.url.rstrip("/").rsplit("/abs/", 1)[-1] == identifier
                          or re.sub(r"v\d+$", "", p.url.rsplit("/abs/", 1)[-1]) == identifier]
                if not papers:
                    return {**fact, "reason": "no matching arXiv metadata"}
                paper = papers[0]
                metadata = {"title": paper.title,
                            "families": [a.split()[-1] for a in paper.authors],
                            "given_names": [_published_given(a) for a in paper.authors]}
            return {**fact, **compare_reference_metadata(fields, metadata)}
    except (httpx.HTTPError, ValueError, TypeError, AttributeError, KeyError, IndexError, ParseError) as exc:
        return {**fact, "reason": type(exc).__name__}
