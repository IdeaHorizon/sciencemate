"""Conservative publication identities shared by retrieval and federation."""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from typing import NamedTuple


def normalize_doi(value: object) -> str:
    text = str(value or "").strip()
    text = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", text, flags=re.I)
    text = re.sub(r"^doi\s*:\s*", "", text, flags=re.I).strip().casefold()
    return "" if text.startswith("hash:") else text


def normalize_title(value: object) -> str:
    # Keep Chinese, complete suffixes and scientific punctuation (e.g. C++/C#).
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    # Publishers differ on word-joining hyphens; keep numeric signs and charges.
    text = re.sub(r"(?<=[^\W\d_])[-‐‑‒–—](?=[^\W\d_])", " ", text)
    return " ".join(text.split())


def _get(record, key):
    return record.get(key) if isinstance(record, Mapping) else getattr(record, key, None)


_ARXIV = re.compile(r"(\d{4}\.\d{4,5}|[a-z][a-z.-]*/\d{7})(v[1-9]\d*)?", re.I)
_ARXIV_LINK = re.compile(r"https?://(?:www\.)?arxiv\.org/(?:abs|pdf|html)/([^?#]+?)(?:\.pdf)?/?(?:[?#].*)?", re.I)
ARXIV_DOI = "10.48550/arxiv."


class ArxivReference(NamedTuple):
    number: str = ""
    version: str = ""
    error: str = ""
    fields: tuple[str, ...] = ()

    @property
    def identifier(self):
        return self.number + self.version


def arxiv_reference(record) -> ArxivReference:
    """Accept only complete identifiers. An unversioned alias cannot erase an explicit version."""
    numbers, versions, fields = set(), set(), []
    for key in ("arxiv_id", "arxiv_url", "url", "pdf_url", "source_url", "doi"):
        raw = str(_get(record, key) or "").strip()
        if not raw:
            continue
        if key == "doi":
            doi = normalize_doi(raw)
            if not doi.startswith(ARXIV_DOI):
                continue
            raw = doi[len(ARXIV_DOI):]
        elif key == "arxiv_id":
            raw = re.sub(r"^arxiv:\s*", "", raw, flags=re.I)
        elif link := _ARXIV_LINK.fullmatch(raw):
            raw = link[1]
        elif key != "arxiv_url":
            continue
        match = _ARXIV.fullmatch(raw)
        if not match:
            return ArxivReference(error="invalid_arxiv_id", fields=(key,))
        fields.append(key)
        numbers.add(match[1].lower())
        if match[2]:
            versions.add(match[2].lower())
    if len(numbers) > 1 or len(versions) > 1:
        return ArxivReference(error="conflicting_arxiv_id", fields=tuple(fields))
    return ArxivReference(next(iter(numbers), ""), next(iter(versions), ""), fields=tuple(fields))


def publication_id(record) -> str:
    """A publication DOI or a specific preprint, without a title fallback."""
    doi = normalize_doi(_get(record, "doi"))
    if doi and not doi.startswith(ARXIV_DOI):
        return doi
    ref = arxiv_reference(record)
    return ARXIV_DOI + ref.identifier if ref.number else ""


def content_key(record) -> str:
    """Match a particular text. A journal DOI can be shared by several preprint versions.

    The compound key is private to matching and storage. Keep the supplied DOI
    unchanged for bibliographies, remote lookups and historical DOI receipts.
    """
    ref = arxiv_reference(record)
    if ref.error:
        return ""
    doi = normalize_doi(_get(record, "doi"))
    if doi and not doi.startswith(ARXIV_DOI):
        if ref.number:
            return f"doi:{doi}|arxiv:{ref.identifier}"
        return doi
    return ARXIV_DOI + ref.identifier if ref.number else ""


def metadata_key_for(records):
    """Allow journal-only hits to contribute to one unambiguous preprint.

    Inspect the whole search before merging. Otherwise a journal-only hit can
    connect two different arXiv numbers in arrival order. An explicit version
    always identifies a separate text. Never use these aliases for file reads.
    """
    preprints = {}
    for record in records:
        doi = normalize_doi(_get(record, "doi"))
        if not doi or doi.startswith(ARXIV_DOI):
            continue
        ref = arxiv_reference(record)
        if ref.number:
            preprints.setdefault(doi, set()).add((ref.version, content_key(record)))
    aliases = {}
    for doi, candidates in preprints.items():
        if len(candidates) == 1:
            version, identity = next(iter(candidates))
            if not version:
                aliases[doi] = identity

    def key(record):
        identity = content_key(record)
        return aliases.get(identity, identity)

    return key


def paper_identity(record) -> str:
    doi = publication_id(record)
    title = normalize_title(_get(record, "title"))
    return doi or ("title:" + title if title else "")


def record_identity(record) -> str:
    """Key for indexing and reusing a specific candidate's text, never for citation."""
    if arxiv_reference(record).error:
        return ""
    return content_key(record) or paper_identity(record)


class PublicationIdentityIndex:
    """Match DOI first; title/year only if it identifies one compatible record.

    Two explicit different DOIs are never merged just because titles agree.
    Ambiguous title-only hits stay separate rather than choosing an arbitrary DOI.
    """
    def __init__(self, *, candidates=()):
        self._key = metadata_key_for(candidates)
        self.dois = {}
        self.titles = {}

    def find(self, record):
        if arxiv_reference(record).error:
            return None
        doi = self._key(record)
        if doi and doi in self.dois:
            return self.dois[doi]
        title = normalize_title(_get(record, "title"))
        key = (title, str(_get(record, "year") or ""))
        matches = [p for p in self.titles.get(key, [])
                   if not doi or self._key(p) in ("", doi)]
        return matches[0] if title and len(matches) == 1 else None

    def remember(self, record, *, alias=None):
        for value in (record, alias):
            if value is None or arxiv_reference(value).error:
                continue
            doi = self._key(value)
            if doi:
                self.dois[doi] = record
            title = normalize_title(_get(value, "title"))
            if title:
                key = (title, str(_get(value, "year") or ""))
                rows = self.titles.setdefault(key, [])
                if not any(p is record for p in rows):
                    rows.append(record)
