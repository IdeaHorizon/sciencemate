"""Publisher journal covers, cached per journal and distinct from paper figures."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import hashlib
import html
from html.parser import HTMLParser
import io
import json
import logging
from pathlib import Path
import re
import sqlite3
import tempfile
import time
from urllib.parse import unquote, urljoin, urlsplit

import httpx
from PIL import Image

from app.config import data_root, settings
from app.services.feed.literature_projection import literature_papers_root

POSITIVE_TTL = 30 * 86400
NEGATIVE_TTL = 86400
MAX_BYTES = 3 * 1024 * 1024
MAX_SOURCE_IMAGE_BYTES = 8 * 1024 * 1024
LOOKUP_VERSION = 2
OPTICA_CATALOG = "https://www.optica.org/Publications"
_SLOTS = asyncio.Semaphore(6)
_OPTICA_LOCK = asyncio.Lock()
_INFLIGHT: dict[str, asyncio.Task] = {}
logger = logging.getLogger(__name__)


def cache_dir() -> Path:
    root = data_root("state") / "feed-journal-covers"
    root.mkdir(parents=True, exist_ok=True)
    return root


def journal_key(name: str) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", html.unescape(name).casefold())


def _issns(*values) -> tuple[str, ...]:
    return tuple(dict.fromkeys(
        match.upper() for value in values
        for match in re.findall(r"\b\d{4}-\d{3}[\dXx]\b", str(value or ""))
    ))


def issns_conflict(first: tuple[str, ...], second: tuple[str, ...]) -> bool:
    return bool(first and second and set(first).isdisjoint(second))


@dataclass(frozen=True)
class Journal:
    name: str
    issns: tuple[str, ...]
    publisher: str
    homepage: str = ""
    edition_issn: str = ""
    discovered: bool = False
    # None for inventory work, False when a recommendation has no serial identity.
    requested: bool | None = None

    @property
    def key(self) -> str:
        # Keep the existing key except when identifiers prove a name collision.
        identity = journal_key(self.name)
        if self.edition_issn:
            identity += ":" + self.edition_issn
        return hashlib.sha256(identity.encode()).hexdigest()[:24]


_NOT_A_JOURNAL_VENUE = re.compile(
    r"\b(?:arxiv|biorxiv|medrxiv|chemrxiv|zenodo|ssrn|preprints?|repository|"
    r"conference (?:proceedings|series|abstracts)|meeting abstracts|eprints|techrxiv|research square)\b|"
    r"^https?://|^www\.", re.I,
)


def _registered_issns(identifiers: tuple[str, ...]) -> tuple[str, ...]:
    """A serial identifier includes a modulo-11 check digit."""
    return tuple(value for value in identifiers if value != "0000-0000" and not (
        sum(int(digit) * weight for digit, weight in zip(value.replace("-", "")[:7], range(8, 1, -1)))
        + (10 if value[-1] == "X" else int(value[-1]))
    ) % 11)


def identify(item, *, metadata: dict | None = None) -> Journal | None:
    if getattr(item, "kind", "") != "paper" or not getattr(item, "venue", ""):
        return None
    extra = item.extra if isinstance(item.extra, dict) else {}
    name = html.unescape(item.venue).strip()
    doi = str(extra.get("doi") or "").lower()
    if _NOT_A_JOURNAL_VENUE.search(name):
        return None
    if metadata is None:
        metadata = {}
        catalog = literature_papers_root() / "literature_catalog.sqlite3"
        key = str(extra.get("catalog_key") or doi)
        if catalog.is_file() and key:
            try:
                with sqlite3.connect(f"file:{catalog}?mode=ro", uri=True) as conn:
                    row = conn.execute("SELECT metadata_json FROM papers WHERE doi=?", (key,)).fetchone()
                metadata = json.loads(row[0]) if row else {}
            except (OSError, sqlite3.Error, ValueError):
                metadata = {}
    provenance = metadata.get("metadata_provenance") or extra.get("metadata_provenance") or {}
    if not isinstance(provenance, dict):
        provenance = {}
    pub_type = str(provenance.get("publication_type") or metadata.get("pub_type") or extra.get("pub_type") or "")
    if (str(provenance.get("source_type") or "").casefold() in {"conference", "repository", "book series"}
            or re.search(r"conference|proceedings|preprint|posted-content|book|dissertation|thesis|dataset|会议|学位", pub_type, re.I)):
        return None
    doi = str(metadata.get("doi") or doi).lower()
    identifiers = _issns(metadata.get("issn"), metadata.get("eissn")) or _issns(
        extra.get("issn"), extra.get("eissn")
    )
    paper_issns = _registered_issns(identifiers)
    # The local metrics table supplies canonical names/ISSNs, including aliases.
    try:
        from nodes.literature.tools.journal_metrics import lookup_journal_metrics
        metrics = lookup_journal_metrics(name, issn=identifiers[0] if identifiers else "",
                                         eissn=identifiers[-1] if identifiers else "")
    except (ImportError, OSError, sqlite3.Error):
        metrics = {}
    metric_issns = _registered_issns(_issns(metrics.get("issn"), metrics.get("eissn")))
    if metrics and not issns_conflict(identifiers, metric_issns):
        name = str(metrics.get("journal") or name)
        identifiers = _issns(*identifiers, *metric_issns)
    publisher = (
        "optica" if doi.startswith("10.1364/") else
        "elsevier" if doi.startswith("10.1016/") else
        "wiley" if doi.startswith(("10.1002/", "10.1111/")) else ""
    )
    from app.services.feed.journal_cover_inventory import candidate_index, enriched
    index = candidate_index()
    listed_venue = index.get(journal_key(item.venue))
    if not listed_venue and not paper_issns:
        return None
    known = (index.get(journal_key(name)) or listed_venue) if paper_issns else listed_venue
    formal_ids = _registered_issns(identifiers)
    if not known and formal_ids:
        identifiers = formal_ids
    journal = Journal(known.name if known else name, identifiers, publisher,
                      discovered=not known and bool(paper_issns),
                      requested=bool(paper_issns or (known and known.issns)))
    source = _read(cache_dir() / f"{journal.key}.source.json")
    source_issns = _issns(source.get("issns"))
    if known:
        known = enriched(known, source)
    if identifiers:
        # Old caches and the portable bundle use a normalized name as their key.
        # A homonym gets its own positive/negative cache and in-flight refresh.
        entry = _read(cache_dir() / f"{journal.key}.json")
        if entry.get("status") != "available":
            from app.services.feed import journal_cover_bundle
            entry = journal_cover_bundle.metadata(journal.key)
        published_ids = source_issns or verified_cover_issns(entry, source)
        if (issns_conflict(identifiers, published_ids or (known.issns if known else ()))
                or issns_conflict(identifiers, cover_issns(entry, source))):
            return enriched(replace(journal, edition_issn=min(identifiers),
                                    discovered=bool(paper_issns), requested=bool(paper_issns)))
        if published_ids and set(identifiers).intersection(published_ids):
            # A name-only inventory row may describe the other publication.
            return enriched(journal, source)
    if known:
        return replace(known, issns=_issns(*identifiers, *known.issns),
                       publisher=known.publisher or publisher, requested=journal.requested)
    return enriched(journal, source)


def _read(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def verified_cover_issns(entry: dict, source: dict) -> tuple[str, ...]:
    """The resolved publisher record can correct older same-name ISSN unions."""
    if entry.get("source_issns"):
        return _issns(entry["source_issns"])
    evidence_urls = {source.get("homepage"), source.get("browser_homepage")} - {"", None}
    if evidence_urls.intersection({entry.get("homepage"), entry.get("source")}):
        if resolved := _issns(source.get("issns")):
            return resolved
    return ()


def cover_issns(entry: dict, source: dict) -> tuple[str, ...]:
    return verified_cover_issns(entry, source) or _issns(entry.get("issns"))


def _write(path: Path, value: dict) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
    Path(handle.name).replace(path)


class _OpticaCovers(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.covers = {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        alt = str(attrs.get("alt") or "").strip()
        if tag == "img" and alt.lower().endswith(" cover"):
            url = urljoin(OPTICA_CATALOG, attrs.get("src") or "")
            if url.startswith("https://opg.optica.org/images/"):
                self.covers[journal_key(alt[:-6])] = url


async def _candidates(journal: Journal, client: httpx.AsyncClient) -> list[tuple[str, str]]:
    publisher = journal.publisher.lower()
    if "elsevier" in publisher:
        return [
            (f"https://ars.els-cdn.com/content/image/X{issn.replace('-', '')}.jpg",
             "publisher_issn_cover") for issn in journal.issns[:2]
        ]
    if "wiley" in publisher or "blackwell" in publisher:
        return [
            (f"https://media.wiley.com/journal/{issn.replace('-', '')}-cover.jpg",
             "publisher_issn_cover") for issn in journal.issns[:2]
        ]
    home = urlsplit(journal.homepage)
    if home.hostname in {"springer.com", "www.springer.com", "link.springer.com"}:
        if match := re.fullmatch(r"/journal/(\d+)/?", home.path):
            product_id = int(match[1])
            return [
                (f"https://media.springernature.com/full/springer-static/cover-hires/journal/{product_id}",
                 journal.homepage),
                (f"https://covers.springernature.com/journals/jpg_width_153_pixels/{product_id:05d}.jpg",
                 journal.homepage),
            ]
    if not any(term in publisher for term in ("optica", "optical society")):
        return []
    async with _OPTICA_LOCK:
        path = cache_dir() / "optica-directory.json"
        directory = _read(path)
        if time.time() - float(directory.get("checked_at", 0)) > POSITIVE_TTL:
            response = await client.get(OPTICA_CATALOG)
            response.raise_for_status()
            from shared.contrib.paper_image_policy import challenge_page
            if challenge_page(response.text):
                return []
            parser = _OpticaCovers()
            parser.feed(response.text)
            directory = {"checked_at": time.time(), "covers": parser.covers}
            _write(path, directory)
    url = directory.get("covers", {}).get(journal_key(journal.name))
    return [(url, OPTICA_CATALOG)] if url else []


# These publisher thumbnails contain only a journal icon on an otherwise blank page.
# Fingerprint the image so a replacement at the same official URL remains eligible.
_JOURNAL_ICONS = {
    # Shared blue book icon returned for multiple Springer titles without a cover.
    "e37043805a2bf65bc8854689f87f284d0595f7556a51f340efaf63d2fc112137",
    # Reports on Progress in Physics
    "75b127f5ae6f5a6a84162a94b62188cab6977d1c7bfd3e66f910f4d4d25629bc",
    "5e3278e3da1ab23e474ffc31485df30da90bdd463e34396d69485c3ca5347367",
    # Journal of Physics G
    "0f1739b14cf6f4fb283bd78a06927c422ff5a30aa6a07ae390d08ab798e4d09b",
    "d2426193471a0fbb0c3374db9440458943f7a0da2ced7947ec2bcf5677e251d6",
    # Machine Learning: Science and Technology
    "df9f17868094d0e0ff58bfecf032f5dabfb652b84e68242b6daed6504f27a5cc",
    # Environmental Research Letters
    "452152f9f522a4116ee41daf8f0d343ff545446d7bcb2883181dc6ead6b62088",
    # Journal of Physics B
    "78f71b6adffee149afcd813932974e7f89d313fc277b046ada9fee4068ca3e33",
    "c31deeb9d9a11e4d9505874ecc88d619e19c05c86012eaff8f3b5801dfa1eb68",
    # Journal of Physics: Condensed Matter
    "849b6085f5816eff9896b1f27ea945036871f5de4b5bdeb862a9e7849c0dd9db",
    "7c4a78f263a79d502c0cccad6f778daa957a3a1ebf35a490ea11ede6dbd0dd53",
    # Journal of Physics: Energy
    "1c82d1b99fd35b7aa9740c6b8fa7d3e7d7d12e5c6c5a6e662fd02420553a7362",
    "603b6a577cfc22e155ce594abb09c781cc0c7b18e7c48c2f556d4e124b1a9176",
    # Journal of Physics: Materials
    "4e646518917635fcbd3bf334b845739d05ef23047df214ef28b022b1897e1f24",
    "ab76090af6765a556e39f3a264fec0a2e67d3d43465e001c035c6c364a7124aa",
}


def invalid_cached_cover(entry: dict) -> bool:
    return invalid_cover_asset(entry.get("image_url")) or (
        (entry.get("source_sha256") or entry.get("sha256")) in _JOURNAL_ICONS
    )


def invalid_cover_asset(url: str | None) -> bool:
    path = unquote(str(url or "").partition("?")[0].partition("#")[0])
    return bool(re.search(r"/(?:data/editors/|bookfiles/book/|headshots?/|(?:editor|headshot)[_-]\d+\.)", path, re.I))


def _cover_url_allowed(url: str) -> bool:
    from shared.contrib.paper_image_policy import image_url_rejection_reason
    # "journal-cover" is disallowed as a paper figure but is the purpose here.
    return not invalid_cover_asset(url) and not image_url_rejection_reason(re.sub("journal[-_]cover", "cover", url, flags=re.I))


async def _get_public(client: httpx.AsyncClient, url: str, *, max_bytes: int = MAX_BYTES) -> httpx.Response:
    """Bounded public-page fetch, including each redirect."""
    from app.services.feed.link_preview import _assert_reachable_and_public
    for _ in range(6):
        await _assert_reachable_and_public(url)
        async with client.stream("GET", url, follow_redirects=False) as response:
            if response.is_redirect:
                url = urljoin(url, response.headers.get("location", ""))
                continue
            response.raise_for_status()
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > max_bytes:
                    raise ValueError("page_too_large")
            # aiter_bytes already decoded compression; do not decode a second time.
            headers = {k: v for k, v in response.headers.items()
                       if k.lower() not in {"content-encoding", "content-length"}}
            return httpx.Response(response.status_code, content=bytes(body),
                                  headers=headers, request=response.request)
    raise ValueError("too_many_redirects")


class _HomepageCovers(HTMLParser):
    """Only explicitly labelled covers on the identified journal homepage."""
    def __init__(self, journal: Journal, url: str):
        super().__init__(convert_charrefs=True)
        self.journal, self.url = journal, url
        self.images: list[str] = []
        self._title = False
        self.title = ""
        self.declared_issns: set[str] = set()
        home = urlsplit(url)
        self.nature_slug = home.path.strip("/") if home.hostname in {"nature.com", "www.nature.com"} else ""
        self._issue_image_depth = 0
        self.issue_links: set[tuple[str, str]] = set()
        self.issue_images: dict[tuple[str, str], str] = {}

    def cover_images(self) -> list[str]:
        return list(dict.fromkeys([u for issue, u in self.issue_images.items() if issue in self.issue_links] + self.images))

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "div" and self.nature_slug:
            if self._issue_image_depth or "app-latest-issue-row__image" in (attrs.get("class") or "").split():
                self._issue_image_depth += 1
        if tag == "meta" and str(attrs.get("name") or "").lower() in {
            "citation_issn", "citation_eissn", "prism.issn", "prism.eissn",
        }:
            self.declared_issns.update(_issns(attrs.get("content")))
        if tag == "title":
            self._title = True
        if tag == "a" and self.nature_slug:
            link = urlsplit(urljoin(self.url, attrs.get("href") or ""))
            issue = re.fullmatch(rf"/{re.escape(self.nature_slug)}/volumes/(\d+)/issues/(\d+)/?", link.path)
            if issue and link.hostname in {"nature.com", "www.nature.com"}:
                self.issue_links.add((issue[1], issue[2]))
        if tag != "img":
            return
        src = attrs.get("data-src") or attrs.get("src") or ""
        if self.nature_slug and "/springer-static/cover-hires/" in src:
            image = urlsplit(src)
            issue = re.fullmatch(r"/[^/]+/springer-static/cover-hires/journal/\d+/(\d+)/(\d+)", image.path)
            label = re.fullmatch(r"Volume\s+(\d+)\s*,?\s*Issue\s+(\d+)", attrs.get("alt") or "", re.I)
            if (self._issue_image_depth and image.scheme == "https" and image.hostname == "media.springernature.com" and issue and label
                    and issue.groups() == label.groups() and _cover_url_allowed(src)):
                self.issue_images[issue.groups()] = src
            return
        label = " ".join(str(attrs.get(k) or "") for k in ("alt", "class", "id"))
        # object-cover describes how an image is scaled, even for staff photos.
        label = re.sub(r"\b(?:object|bg)-cover\b", "", label, flags=re.I)
        if re.search(r"editor[-\s]+in[-\s]+chief|editorial[-\s]+board|headshot|profile[-\s]+(?:photo|picture)", label, re.I):
            return
        if not re.search(r"cover|封面", label + " " + src, re.I):
            return
        alt = str(attrs.get("alt") or "").strip()
        # A related journal's named cover is not this journal's cover.
        named = re.sub(r"(?i)^cover(?: image)?(?: of)?(?: the)?(?: current issue)?(?: for| from| of)?\s*", "", alt)
        named = re.sub(r"(?i)\s+(?:journal )?cover(?: image)?.*$", "", named)
        named = re.sub(r"(?i)\s+(?:january|february|march|april|may|june|july|august|september|october|november|december|volume|vol\.)\b.*$", "", named).strip(" :-")
        generic = journal_key(named) in {"", "issue", "journal", "currentissue", "featuredcurrentissue"}
        page_name = self.title.split("|")[0].strip()
        if not generic and journal_key(named) not in journal_key(self.journal.name) and journal_key(named) != journal_key(page_name):
            return
        url = urljoin(self.url, src)
        if src and _cover_url_allowed(url) and url not in self.images:
            self.images.append(url)

    def handle_endtag(self, tag):
        if tag == "title":
            self._title = False
        if tag == "div" and self._issue_image_depth:
            self._issue_image_depth -= 1

    def handle_data(self, data):
        if self._title:
            self.title += data


class _MDPIIssue(HTMLParser):
    """The journal page links to an ISSN/volume/issue and that page labels its cover."""

    def __init__(self, page_url: str, issns: tuple[str, ...], slug: str):
        super().__init__(convert_charrefs=True)
        self.page_url = page_url
        self.issns = issns
        self.slug = slug
        self.volumes: dict[int, str] = {}
        self.issues: dict[tuple[int, int], str] = {}
        self.images: dict[int, str] = {}

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == "a":
            link = urlsplit(urljoin(self.page_url, fields.get("href") or ""))
            match = re.fullmatch(r"/([\dX-]+)/(\d+)(?:/(\d+))?/?", link.path, re.I)
            if link.hostname in {"mdpi.com", "www.mdpi.com"} and match and match[1].upper() in self.issns:
                page = "https://www.mdpi.com" + link.path.rstrip("/")
                if match[3]:
                    self.issues[int(match[2]), int(match[3])] = page
                else:
                    self.volumes[int(match[2])] = page
        if tag != "img":
            return
        issue = re.fullmatch(r"/[^/]+/(\d+)(?:/(\d+))?/?", urlsplit(self.page_url).path)
        if not issue:
            return
        volume = int(issue[1])
        label = (fields.get("alt") or "").strip()
        if issue[2] and label.casefold() == "journal issue cover image":
            number = int(issue[2])
        elif (marked := re.fullmatch(r"Volume\s+(\d+),\s*Issue\s+(\d+)", label, re.I)) and int(marked[1]) == volume:
            number = int(marked[2])
            if issue[2] and number != int(issue[2]):
                return
        else:
            return
        image = urlsplit(urljoin(self.page_url, fields.get("data-src") or fields.get("src") or ""))
        slug = re.escape(self.slug)
        pattern = rf"/data/covers/{slug}/(?:big_|small_)?cover-{slug}-v0*{volume}-i0*{number}\.(?:png|jpe?g|webp)"
        if image.hostname == "mdpi-res.com" and image.scheme == "https" and re.fullmatch(pattern, image.path, re.I):
            self.images[number] = image.geturl()


async def _homepage_candidates(journal: Journal, client: httpx.AsyncClient) -> list[tuple[str, str]]:
    if not journal.homepage:
        return []
    response = await _get_public(client, re.sub(r"^http://", "https://", journal.homepage))
    from shared.contrib.paper_image_policy import challenge_page
    if challenge_page(response.text):
        raise ValueError("challenge_page")
    parser = _HomepageCovers(journal, str(response.url))
    parser.feed(response.text)
    if issns_conflict(journal.issns, tuple(parser.declared_issns)):
        raise ValueError("homepage_journal_identity_unconfirmed")
    # Homepage redirects sometimes land on a generic publisher catalogue.
    identity = journal_key(journal.name) in journal_key(parser.title)
    identity = identity or bool(set(_issns(response.text)) & set(journal.issns))
    if not identity:
        raise ValueError("homepage_journal_identity_unconfirmed")
    home = response.url
    if home.host in {"mdpi.com", "www.mdpi.com"} and (match := re.fullmatch(r"/journal/([a-z0-9_-]+)/?", home.path)):
        issue_index = _MDPIIssue(str(home), journal.issns, match[1])
        issue_index.feed(response.text)
        # The volume usually indexes several published covers in one request.
        links = [issue_index.volumes[max(issue_index.volumes)]] if issue_index.volumes else []
        links.extend(issue_index.issues[i] for i in sorted(issue_index.issues, reverse=True)[:2])
        for link in links:
            try:
                page = await _get_public(client, link)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in (404, 410):
                    continue
                raise
            if challenge_page(page.text):
                raise ValueError("challenge_page")
            if page.url.host not in {"mdpi.com", "www.mdpi.com"} or page.url.path.rstrip("/") != urlsplit(link).path:
                continue
            issue_page = _MDPIIssue(str(page.url), journal.issns, match[1])
            issue_page.feed(page.text)
            if issue_page.images:
                return [(issue_page.images[max(issue_page.images)], str(page.url))]
        return []
    return [(url, str(response.url)) for url in parser.cover_images()[:3]]


async def _download(client: httpx.AsyncClient, url: str) -> tuple[bytes, dict] | None:
    if not _cover_url_allowed(url):
        return None
    response = await _get_public(client, url, max_bytes=MAX_SOURCE_IMAGE_BYTES)
    if not _cover_url_allowed(str(response.url)):
        return None
    content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
    return validate_image(response.content, content_type, url)


def validate_image(body: bytes, content_type: str, url: str) -> tuple[bytes, dict] | None:
    from shared.contrib.paper_image_policy import image_bytes_rejection_reason
    if (content_type not in {"", "application/octet-stream", "image/jpeg", "image/png", "image/webp"}
            or not _cover_url_allowed(url) or len(body) > MAX_SOURCE_IMAGE_BYTES):
        return None
    if image_bytes_rejection_reason(body):
        return None
    try:
        with Image.open(io.BytesIO(body)) as image:
            actual_type = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}.get(image.format)
            if not actual_type:
                return None
            content_type = actual_type
            width, height = image.size
            if width * height > 20_000_000:
                return None
            image.verify()
    except Exception:
        return None
    if width < 80 or height < 100 or not 0.35 <= width / height <= 1.2:
        return None
    original_sha = hashlib.sha256(body).hexdigest()
    if original_sha in _JOURNAL_ICONS:
        return None
    if len(body) > MAX_BYTES or width > 768 or height > 1024:
        with Image.open(io.BytesIO(body)) as source:
            picture = source.convert("RGB")
            picture.thumbnail((768, 1024), Image.Resampling.LANCZOS)
            output = io.BytesIO()
            picture.save(output, format="JPEG", quality=88)
            body = output.getvalue()
            width, height = picture.size
            content_type = "image/jpeg"
    digest = hashlib.sha256(body).hexdigest()
    if digest in _JOURNAL_ICONS:
        return None
    return body, {
        "content_type": content_type, "width": width, "height": height,
        "sha256": digest, "image_url": url, "original_sha256": original_sha,
    }


def save_cover(journal: Journal, result: tuple[bytes, dict], source: str, *, method: str) -> None:
    root = cache_dir()
    body, details = result
    with tempfile.NamedTemporaryFile(dir=root, delete=False) as handle:
        handle.write(body)
    Path(handle.name).replace(root / f"{journal.key}.image")
    entry = {
        "kind": "journal_cover", "journal": journal.name, "issns": list(journal.issns),
        "publisher": journal.publisher, "homepage": journal.homepage,
        "checked_at": time.time(), "status": "available", "lookup_version": LOOKUP_VERSION,
        "source": source, "method": method, **details,
    }
    entry["source_issns"] = verified_cover_issns(entry, _read(root / f"{journal.key}.source.json"))
    _write(root / f"{journal.key}.json", entry)


_TRANSIENT_FAILURES = {
    "ConnectError", "ReadError", "ConnectTimeout", "ReadTimeout", "TimeoutError",
    "RemoteProtocolError", "HTTP_500", "HTTP_502", "HTTP_503", "HTTP_504",
}


def _temporary_failure(entry: dict) -> bool:
    if entry.get("status") != "unavailable":
        return False
    reason = entry.get("failure_reason")
    if reason == "cover_not_found" and entry.get("attempts"):
        return all(attempt.get("result") in _TRANSIENT_FAILURES for attempt in entry["attempts"])
    return reason in _TRANSIENT_FAILURES


async def refresh(journal: Journal) -> None:
    """One bounded background fetch; no publication or model request involved."""
    if not settings.feed_external_fetch_enabled:
        return
    root = cache_dir()
    entry = {
        "kind": "journal_cover", "journal": journal.name, "issns": list(journal.issns),
        "publisher": journal.publisher, "homepage": journal.homepage,
        "checked_at": time.time(), "status": "unavailable", "attempts": [],
        "lookup_version": LOOKUP_VERSION,
    }
    try:
        async with _SLOTS:
            async with asyncio.timeout(30):
                if (journal.requested or journal.discovered or journal.edition_issn) and not journal.homepage:
                    from app.services.feed.journal_cover_inventory import enriched, resolve_sources
                    entry["source_lookup_attempted"] = True
                    entry["retry_at"] = time.time() + 300
                    await resolve_sources([journal])
                    journal = enriched(journal)
                    entry.update(issns=list(journal.issns), publisher=journal.publisher, homepage=journal.homepage)
                    source = _read(root / f"{journal.key}.source.json")
                    if journal.homepage or time.time() - float(source.get("checked_at") or 0) < NEGATIVE_TTL:
                        # A real source response can now use the ordinary cover TTL.
                        entry.pop("retry_at", None)
                async with httpx.AsyncClient(
                    timeout=6, follow_redirects=True,
                    headers={"User-Agent": "ScienceMate-journal-covers/1.0"},
                ) as client:
                    for lookup in (_candidates, _homepage_candidates):
                        for url, source in await lookup(journal, client):
                            attempt = {"url": url}
                            entry["attempts"].append(attempt)
                            try:
                                result = await _download(client, url)
                            except Exception as exc:
                                attempt["result"] = f"HTTP_{exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
                                continue
                            if not result:
                                attempt["result"] = "not_valid_cover"
                                continue
                            body, details = result
                            target = root / f"{journal.key}.image"
                            with tempfile.NamedTemporaryFile(dir=root, delete=False) as handle:
                                handle.write(body)
                            Path(handle.name).replace(target)
                            entry.update(details, status="available", source=source)
                            entry["source_issns"] = verified_cover_issns(entry, _read(root / f"{journal.key}.source.json"))
                            break
                        if entry["status"] == "available":
                            break
                    if entry["status"] != "available":
                        entry["failure_reason"] = "cover_not_found" if journal.homepage or journal.publisher else "journal_homepage_unresolved"
    except Exception as exc:
        entry["failure_reason"] = f"HTTP_{exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else (
            str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        )
    # A transient refresh failure must not destroy a previously valid cover.
    previous = _read(root / f"{journal.key}.json")
    if "retry_at" not in entry and _temporary_failure(entry):
        failures = min(6, int(previous.get("transient_failures", 0)) + 1)
        entry.update(transient_failures=failures,
                     retry_at=time.time() + min(NEGATIVE_TTL, 3600 * 2 ** (failures - 1)))
    if (entry["status"] != "available" and previous.get("status") == "available"
            and not invalid_cached_cover(previous)
            and not issns_conflict(journal.issns, cover_issns(previous, _read(root / f"{journal.key}.source.json")))):
        try:
            valid_previous = hashlib.sha256((root / f"{journal.key}.image").read_bytes()).hexdigest() == previous.get("sha256")
        except OSError:
            valid_previous = False
        if valid_previous:
            entry = {**previous, "checked_at": time.time(), "refresh_failed": True}
    _write(root / f"{journal.key}.json", entry)


def _refresh_due(entry: dict) -> bool:
    if entry.get("retry_at") and entry.get("status") != "available":
        return time.time() >= float(entry["retry_at"])
    ttl = POSITIVE_TTL if entry.get("status") == "available" and not entry.get("refresh_failed") else NEGATIVE_TTL
    # Older caches recorded timeouts without an explicit retry deadline.
    if _temporary_failure(entry):
        ttl = 3600
    return (entry.get("status") != "available" and entry.get("lookup_version") != LOOKUP_VERSION
            or time.time() - float(entry.get("checked_at", 0)) >= ttl)


def needs_refresh(journal: Journal) -> bool:
    return _cover_lookup_due(journal, metadata(journal))


def _cover_lookup_due(journal: Journal, entry: dict) -> bool:
    # Give records made before on-demand source discovery a single new attempt.
    return ((journal.discovered or journal.requested) and entry.get("failure_reason") == "journal_homepage_unresolved"
            and not entry.get("source_lookup_attempted")) or _refresh_due(entry)


def metadata(journal: Journal) -> dict:
    """A shipped cover is available even on a machine with an empty cache."""
    root = cache_dir()
    entry = _read(root / f"{journal.key}.json")
    if entry.get("status") == "available":
        source = _read(root / f"{journal.key}.source.json")
        if not invalid_cached_cover(entry) and not issns_conflict(journal.issns, cover_issns(entry, source)):
            return entry
        entry = {}
    from app.services.feed import journal_cover_bundle
    bundled = journal_cover_bundle.metadata(journal.key)
    if not bundled or issns_conflict(journal.issns, cover_issns(bundled, {})):
        return entry
    if entry.get("checked_at"):
        bundled.update(checked_at=entry["checked_at"], refresh_failed=True)
    return bundled


async def ensure(journal: Journal) -> None:
    await asyncio.shield(_schedule(journal))


def _schedule(journal: Journal) -> asyncio.Task:
    if journal.key not in _INFLIGHT:
        task = asyncio.create_task(refresh(journal))
        _INFLIGHT[journal.key] = task
        def done(result):
            _INFLIGHT.pop(journal.key, None)
            if not result.cancelled() and result.exception():
                logger.warning("Journal cover task failed for %s: %s", journal.name,
                               type(result.exception()).__name__)
        task.add_done_callback(done)
    return _INFLIGHT[journal.key]


def get_or_schedule(item) -> tuple[tuple[bytes, str] | None, bool]:
    """Return a cached cover immediately; queue any network work once per journal."""
    journal = identify(item)
    if journal is None:
        return None, False
    can_refresh = (settings.feed_external_fetch_enabled and settings.feed_collector_enabled
                   and journal.requested is not False)
    if journal.discovered:
        from app.services.feed.journal_cover_inventory import remember
        try:
            journal = remember(journal, timeout=0)
        except (sqlite3.Error, OSError) as exc:
            # Without the reserved key, a name-only cached cover might belong
            # to another journal. Let the next card request retry a busy writer.
            code = getattr(exc, "sqlite_errorcode", 0) & 0xff
            return None, code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    root = cache_dir()
    entry = metadata(journal)
    due = _cover_lookup_due(journal, entry)
    asset = None
    if entry.get("status") == "available" and entry.get("method") != "bundled":
        try:
            body = (root / f"{journal.key}.image").read_bytes()
            if hashlib.sha256(body).hexdigest() == entry.get("sha256"):
                asset = body, entry["content_type"]
            else:
                due = True
        except (OSError, KeyError):
            due = True
    if asset is None and entry.get("status") == "available":
        from app.services.feed import journal_cover_bundle
        bundled = journal_cover_bundle.metadata(journal.key)
        if bundled and not issns_conflict(journal.issns, cover_issns(bundled, {})):
            asset = journal_cover_bundle.read(journal.key)
            if asset is None:
                due = True
    if due and can_refresh and journal.key not in _INFLIGHT:
        _schedule(journal)
    return asset, asset is None and journal.key in _INFLIGHT
