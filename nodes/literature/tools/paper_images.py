"""Extract an auditable representative image from an already cached paper PDF.

This module is downstream of the existing full-text strategy. It never searches
for a paper and never changes whether a PDF is considered downloaded.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import time
from collections.abc import Callable
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from shared.contrib.literature_identity import arxiv_reference, content_key, normalize_doi
from shared.contrib.paper_image_policy import (
    challenge_page, image_bytes_rejection_reason, image_record_rejection_reason,
    image_url_rejection_reason, may_have_known_ui_image_size, springer_figure_doi,
)

IMAGE_SCHEMA_VERSION = 1
_MODEL_TERMS = ("graphical abstract", "architecture", "framework", "model overview", "pipeline", "schematic", "system overview", "structure", "流程图", "架构", "框架", "模型结构", "系统结构")
_RESULT_TERMS = ("accuracy", "precision", "recall", "f1", "auc", "ablation", "experimental results", "performance comparison", "baseline", "结果", "对比实验", "消融实验")


def _paper_image_id(paper: dict[str, Any]) -> str:
    identity = "|".join(str(paper.get(key) or "").strip().lower() for key in ("doi", "url", "title"))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]


def _caption_score(page_text: str, image_index: int, image_count: int = 1) -> tuple[int, str]:
    text = " ".join((page_text or "").lower().split())
    # 不再默认奖励首页第一张图：很多 PDF 首页第一张图是出版社 logo。
    score = 0
    score += sum(10 for term in _MODEL_TERMS if term in text)
    score -= sum(12 for term in _RESULT_TERMS if term in text)
    if image_count != 1:
        return score, ""
    match = re.search(r"\b(?:figure|fig\.?|图)\s*([0-9]+[a-z]?)", text, re.I)
    return score, (f"Figure {match.group(1)}" if match else "")


def _visual_score(image: Any) -> dict[str, Any]:
    width, height = image.size
    aspect = width / height if height else 0.0
    score = 15
    if aspect > 1.5:
        score += 25
    elif aspect > 1.2:
        score += 15
    elif 0 < aspect < 0.8:
        score -= 15
    try:
        colours = image.convert("RGB").getcolors(maxcolors=50_000)
        colour_count = len(colours) if colours is not None else 50_001
    except Exception:
        colour_count = 0
    if 5 < colour_count < 500:
        score += 20
    elif colour_count > 5_000:
        score -= 15
    if width < 200 or height < 100:
        score -= 30
    if width >= 400 and height >= 200:
        score += 10
    return {"score": score, "width": width, "height": height, "aspect_ratio": round(aspect, 4)}


def _unavailable(reason: str) -> dict[str, Any]:
    return {"schema_version": IMAGE_SCHEMA_VERSION, "status": "unavailable", "path": "", "url": "", "source": "", "method": "", "page": None, "figure_label": "", "score": None, "width": None, "height": None, "sha256": "", "reason": reason}


def generate_title_card(paper: dict[str, Any], output_dir: str, *, image_subdir: str = "images") -> dict[str, Any]:
    """Generate an explicit placeholder image when no paper image is available.

    This is not treated as a paper figure: the provenance is marked as
    ``generated/title_card`` so consumers can distinguish it from remote or
    PDF-derived images.
    """
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception as exc:  # pragma: no cover
        return _unavailable(f"title_card_dependency_missing:{type(exc).__name__}")
    title = " ".join(str(paper.get("title") or "Untitled paper").split()).strip() or "Untitled paper"
    width, height = 1600, 900
    image = Image.new("RGB", (width, height), (28, 39, 58))
    draw = ImageDraw.Draw(image)
    # Keep the card legible without requiring an image-generation model.
    draw.rectangle((70, 70, width - 70, height - 70), outline=(111, 190, 170), width=4)
    font_candidates = (
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    )
    font = None
    for candidate in font_candidates:
        try:
            font = ImageFont.truetype(candidate, 58)
            break
        except Exception:
            continue
    if font is None:
        font = ImageFont.load_default()
    # Wrap by rendered width so both Latin and CJK titles remain inside card.
    lines: list[str] = []
    current = ""
    for char in title:
        trial = current + char
        if current and draw.textlength(trial, font=font) > width - 240:
            lines.append(current)
            current = char
        else:
            current = trial
    if current:
        lines.append(current)
    lines = lines[:8]
    text = "\n".join(lines)
    bbox = draw.multiline_textbbox((0, 0), text, font=font, spacing=18, align="center")
    x = (width - (bbox[2] - bbox[0])) / 2
    y = (height - (bbox[3] - bbox[1])) / 2
    draw.multiline_text((x, y), text, font=font, fill=(242, 247, 250), spacing=18, align="center")
    target_dir = Path(output_dir) / image_subdir
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{_paper_image_id(paper)}_title_card.png"
    try:
        image.save(target, format="PNG", optimize=True)
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
    except Exception as exc:
        return _unavailable(f"title_card_write_failed:{type(exc).__name__}")
    return {
        "schema_version": IMAGE_SCHEMA_VERSION,
        "status": "generated",
        "path": str(target.resolve()),
        "url": "",
        "source": "generated",
        "method": "title_card",
        "page": None,
        "figure_label": "",
        "score": None,
        "width": width,
        "height": height,
        "sha256": digest,
        "reason": "no_remote_or_pdf_image",
    }


def _arxiv_id(paper: dict[str, Any]) -> str:
    return arxiv_reference(paper).identifier


_VOID_TAGS = frozenset("area base br col embed hr img input link meta param source track wbr".split())
_RELATED_SECTION = re.compile(
    r"(?:^|[\s_-])(?:recommend(?:ed|ations?)?|related[-_\s]*(?:articles?|papers?|content|items?|stories|"
    r"reading|research|publications?|links?)|related(?=$|\s)|similar[-_\s]*(?:articles?|papers?|content)|"
    r"further[-_\s]*reading|articles?[-_\s]*citing|cited[-_\s]*by|you[-_\s]*may[-_\s]*also[-_\s]*like)"
    r"(?:$|[\s_-])", re.I,
)

# Container identifiers describe site furniture. Do not inspect the paper's prose or captions.
_SITE_PROMOTION = re.compile(
    r"(?:^|[\s_-])(?:ads|ad[-_ ]*(?:slot|unit|container|block)|advertisements?|advertising|adverts?|sponsor[-_ ]*(?:logos?|strip|block)|"
    r"(?:download[-_ ]*(?:the[-_ ]*)?app|app[-_ ]*download)|(?:site|page|masthead|promo|detail)[-_ ]*banner|"
    r"(?:site|global)[-_ ]*(?:header|branding|masthead)|publisher[-_ ]*branding|"
    r"(?:site|header|masthead)[-_ ]*logo|xsdlogotop|socialnet|social[-_ ]*(?:links|icons|wrapp?er)|"
    r"customblock[-_ ]*issn|issn[-_ ]*(?:block|badge|barcode)|(?:article|citation)[-_ ]*metrics?[-_ ]*(?:badge|widget))"
    r"(?:$|[\s_-])", re.I,
)
_SPONSOR_SECTION = re.compile(r"(?:^|[\s_-])(?:sponsors?|funders?|sponsorship)(?:$|[\s_-])", re.I)

_ARTICLE_FIGURE_CONTAINER = re.compile(
    r"(?:^|[\s_-])(?:graphical[-_ ]*abstract|toc[-_ ]*(?:graphic|image)|abst[-_ ]toc)(?:$|[\s_-])", re.I,
)


def _site_furniture(stack: list[tuple[str, dict]]) -> bool:
    inside_article = False
    for tag, attrs in stack:
        roles = (attrs.get("role") or "").lower().split()
        if tag in {"nav", "footer", "template"} or set(roles).intersection({"navigation", "contentinfo", "banner"}):
            return True
        labels = " ".join(str(attrs.get(k) or "") for k in (
            "class", "id", "aria-label", "data-test", "data-track-context",
        ))
        if _RELATED_SECTION.search(labels) or _SITE_PROMOTION.search(labels):
            return True
        inside_article = inside_article or tag == "article"
        if (not inside_article or tag == "aside") and _SPONSOR_SECTION.search(labels):
            return True
    return False


def _paper_doi(paper: dict[str, Any]) -> str:
    value = paper.get("doi")
    if not value and re.match(r"https?://(?:dx\.)?doi\.org/", str(paper.get("url") or ""), re.I):
        value = paper["url"]
    return normalize_doi(value)


def _springer_full_figure(url: str) -> str:
    if not springer_figure_doi(url):
        return ""
    parts = urlsplit(url)
    path = re.sub(r"^/(?:lw\d+|m\d+|w\d+(?:h\d+)?)/", "/full/", parts.path)
    return parts._replace(path=path).geturl() if path != parts.path else ""


def _largest_srcset(value: str) -> str:
    # A lone unqualified source is often just a WebP copy of the same preview.
    if not value or "data:" in value.lower():
        return ""
    best_size, best_url = 0.0, ""
    for entry in value.split(","):
        fields = entry.split()
        if len(fields) != 2 or not re.fullmatch(r"\d+(?:\.\d+)?[wx]", fields[1]):
            continue
        size = float(fields[1][:-1])
        if size > best_size:
            best_size, best_url = size, fields[0]
    return best_url


class _ArticleImages(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, dict]] = []
        self.figures, self.labelled, self.metadata, self.unscoped = [], [], [], []
        self.doi = ""
        self.is_ojs = False
        self.site_images: set[str] = set()
        self.last_metadata_image: dict[str, str] = {}

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == "picture":
            attrs.pop("picture_variant", None)
        if tag not in _VOID_TAGS:
            self.stack.append((tag, attrs))
        if tag == "source" and self.stack and self.stack[-1][0] == "picture":
            candidate = _largest_srcset(attrs.get("srcset") or "")
            if candidate:
                self.stack[-1][1].setdefault("picture_variant", candidate)
        if tag not in {"meta", "img"}:
            return
        if _site_furniture([*self.stack, (tag, attrs)]):
            if tag == "img":
                self.site_images.update(str(attrs[k]) for k in ("data-src", "src") if attrs.get(k))
            return
        tags = {ancestor for ancestor, _ in self.stack}
        if tag == "meta":
            key = (attrs.get("property") or attrs.get("name") or "").lower()
            if key == "citation_doi" and "head" in tags and not self.doi:
                self.doi = normalize_doi(attrs.get("content"))
            content = attrs.get("content") or ""
            if key == "generator" and "head" in tags and content.casefold().startswith("open journal systems"):
                self.is_ojs = True
            family = key.partition(":")[0]
            if key in {"og:image", "og:image:url", "twitter:image", "citation_image"}:
                self.last_metadata_image[family] = content
                self.metadata.append((content, ""))
            if key in {"og:image:alt", "twitter:image:alt"} and re.fullmatch(
                r"(?:[\w.-]+\s+){0,4}(?:logo|favicon|icon)", content.strip(), re.I,
            ):
                self.site_images.add(self.last_metadata_image.get(family, ""))
            return
        src = attrs.get("data-src") or attrs.get("src") or ""
        label = " ".join(str(attrs.get(k) or "") for k in ("alt", "id", "class", "title"))
        labelled = re.search(r"\bfig(?:ure)?[ ._-]*\d|graphical[ _-]*abstract|article[ _-]*image", label, re.I)
        if "figure" in tags or any(
            _ARTICLE_FIGURE_CONTAINER.search(f"{a.get('id') or ''} {a.get('class') or ''}")
            for _, a in self.stack
        ):
            group = self.figures
        elif labelled or "/graphical-abstract/" in src.partition("?")[0].lower():
            group = self.labelled
        elif (attrs.get("data-uploadpic") or attrs.get("vsbhref")) and any(
            {"trs_editor_view", "v_news_content"}.intersection((a.get("class") or "").lower().split())
            for _, a in self.stack
        ):
            # Editor-uploaded attachments inside the news article, distinct from its site template.
            group = self.labelled
        elif re.search(r"[/_.-](?:fig(?:ure)?|gr|g)\d+", src, re.I):
            group = self.unscoped
        else:
            return
        variant = attrs.get("data-full-src") or attrs.get("data-large_image") or _largest_srcset(
            attrs.get("data-srcset") or attrs.get("srcset") or ""
        )
        for ancestor, a in reversed(self.stack):
            if variant:
                break
            if ancestor == "picture":
                variant = a.get("picture_variant")
            elif ancestor == "a" and re.search(r"\.(?:png|jpe?g|webp|gif)(?:[?#]|$)", a.get("href") or "", re.I):
                variant = a["href"]
        group.append((src, variant or ""))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break


def _article_image_candidates(html: str, base_url: str, paper_doi: str = "") -> tuple[list[list[str]], str]:
    """Each figure gets a high-resolution candidate and its own published fallback."""
    if challenge_page(html):
        return [], paper_doi
    parser = _ArticleImages()
    parser.feed(html)
    paper_doi = paper_doi or parser.doi
    if parser.is_ojs and (not parser.doi or parser.doi != paper_doi):
        # A DOI may redirect to the journal index. Even an explicitly marked figure there
        # can belong to a different article in the table of contents.
        try:
            route = urlsplit(base_url).path.rstrip("/").rsplit("/", 1)[-1].lower()
        except ValueError:
            return [], paper_doi
        if route in {"", "index", "index.php"}:
            return [], paper_doi

    def resolve(value: str) -> str:
        if not value:
            return ""
        try:
            url = urljoin(base_url, value.strip())
            parts = urlsplit(url)
            if parts.scheme not in {"http", "https"} or not parts.hostname or "cover" in url.lower():
                return ""
            return "" if image_url_rejection_reason(url, paper_doi=paper_doi) else url
        except ValueError:
            return ""

    groups = []
    seen = set()
    # Metadata often advertises the same site logo shown in the masthead or footer.
    # A figure explicitly embedded in the paper can still use the same asset.
    site_images = {resolve(src) for src in parser.site_images}
    metadata = [entry for entry in parser.metadata if resolve(entry[0]) not in site_images]
    for src, variant in [*parser.figures, *parser.labelled, *metadata, *parser.unscoped]:
        url = resolve(src)
        if not url:
            continue
        alt = resolve(variant)
        # New variants must come from the article origin or the original figure's origin.
        if alt and urlsplit(alt)[:2] not in {urlsplit(base_url)[:2], urlsplit(url)[:2]}:
            alt = ""
        variants = (_springer_full_figure(url), alt, url)
        candidates = [v for v in dict.fromkeys(variants) if v and v not in seen]
        if candidates:
            groups.append(candidates)
            seen.update(candidates)
    return groups, paper_doi


def _image_urls_from_html(html: str, base_url: str) -> list[str]:
    groups, _ = _article_image_candidates(html, base_url)
    return [url for group in groups for url in group]


def _image_url_from_html(html: str, base_url: str) -> str:
    return next(iter(_image_urls_from_html(html, base_url)), "")


def _is_image_response(response: httpx.Response) -> bool:
    content_type = (response.headers.get("content-type") or "").lower()
    magic = response.content[:12]
    return "image/" in content_type or magic.startswith((b"\x89PNG", b"\xff\xd8\xff", b"GIF8", b"RIFF"))


def _response_failure_reason(response: httpx.Response) -> str:
    """Return an auditable category for a failed HTTP/image response."""
    status = int(response.status_code)
    body = response.content[:8192].lower()
    anti_bot = (b"cloudflare" in body or b"captcha" in body or b"challenge" in body
                or b"just a moment" in body or b"cf-chl" in body)
    if status in (401, 403) and anti_bot:
        return "captcha_or_anti_bot"
    if status == 403:
        return "http_403"
    if status == 429:
        return "http_429"
    if status >= 500:
        return "http_5xx"
    if status >= 400:
        return "http_error"
    if not _is_image_response(response) or len(response.content) < 256:
        return "invalid_image_response"
    return ""


def _probe_hash_rejection(response: httpx.Response, client: httpx.Client, reject_url: Callable[[str], str]) -> str:
    if response.status_code != 206:
        return image_bytes_rejection_reason(response.content)
    content_range = re.fullmatch(r"bytes 0-\d+/(\d{1,15})", response.headers.get("content-range", ""), re.I)
    if not content_range:
        return ""
    size = int(content_range[1])
    if len(response.content) == size:
        return image_bytes_rejection_reason(response.content)
    # Size only determines whether to fetch the remainder. Legitimate figures
    # of the same size are accepted unless their full bytes also match.
    if len(response.content) > size or not may_have_known_ui_image_size(size):
        return ""
    with client.stream("GET", str(response.url), headers={"Range": f"bytes=0-{size - 1}"}) as full:
        if reason := reject_url(str(full.url)):
            return reason
        if full.status_code not in {200, 206}:
            return "image_verification_incomplete"
        body = bytearray()
        for chunk in full.iter_bytes(chunk_size=8192):
            if len(body) + len(chunk) > size:
                return ""  # The file cannot match the candidate size.
            body.extend(chunk)
        if len(body) != size:
            return "image_verification_incomplete"
        return image_bytes_rejection_reason(bytes(body))


def _verify_image_url_detailed(client: httpx.Client, url: str, paper_doi: str = "", *,
                               rejected_urls: dict[str, str] | None = None) -> tuple[bool, str]:
    def reject_url(target: str) -> str:
        return (rejected_urls or {}).get(target) or image_url_rejection_reason(target, paper_doi=paper_doi)

    if reason := reject_url(url):
        return False, reason
    try:
        response = client.get(url, headers={"Range": "bytes=0-4095"})
        reason = (reject_url(str(response.url)) or _response_failure_reason(response)
                  or _probe_hash_rejection(response, client, reject_url))
        return not bool(reason), reason
    except httpx.TimeoutException:
        return False, "network_timeout"
    except httpx.HTTPError:
        return False, "network_error"


def _verify_image_url(client: httpx.Client, url: str) -> bool:
    ok, _ = _verify_image_url_detailed(client, url)
    return ok


def _cached_image_urls(output_dir: str) -> tuple[Path, dict[str, Any]]:
    path = Path(output_dir) / "image_urls.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return path, data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return path, {}


def _rejected_archive_images(output_dir: str, paper: dict, cached: dict | None, doi: str) -> dict[str, str]:
    records = [paper.get("image"), cached]
    # The full-text path initializes a fresh image record before entering image lookup.
    # Its on-disk article index still holds the provenance for the previous selection.
    try:
        prior = json.loads((Path(output_dir) / "index.json").read_text(encoding="utf-8"))
        if isinstance(prior, dict):
            records.append(prior.get("image"))
    except (OSError, ValueError):
        pass
    rejected = {}
    for record in records:
        if isinstance(record, dict) and record.get("url"):
            reason = image_record_rejection_reason(record, paper_doi=doi)
            if reason:
                rejected[str(record["url"])] = reason
    return rejected


def _publisher_page_candidates(paper: dict[str, Any], doi: str) -> list[tuple[str, str]]:
    """为常见出版社补充不依赖 DOI 重定向的文章页候选。"""
    if not doi:
        return []
    venue = str(paper.get("venue") or paper.get("journal") or "").lower()
    encoded = doi.strip()
    candidates: list[tuple[str, str]] = []
    if doi.startswith("10.1103/"):
        aps_journal = "prl" if "physical review letters" in venue else "pre" if "physical review e" in venue else "prfluids" if "physical review fluids" in venue else "pre"
        candidates.extend([
            (f"https://journals.aps.org/{aps_journal}/article/{encoded}", "aps_landing"),
            (f"https://journals.aps.org/{aps_journal}/article/{encoded}/figures/1/medium", "aps_figure"),
        ])
    elif doi.startswith("10.1063/"):
        # AIP 的 DOI 页面可通过 doi.org 跳转；部分期刊也接受 /doi/路径。
        candidates.extend([
            (f"https://pubs.aip.org/doi/{encoded}", "aip_landing"),
            (f"https://pubs.aip.org/aip/{encoded}", "aip_landing"),
        ])
    elif doi.startswith("10.1088/"):
        candidates.extend([
            (f"https://iopscience.iop.org/article/{encoded}", "iop_landing"),
            (f"https://iopscience.iop.org/article/{encoded}/figure/1", "iop_figure"),
        ])
    elif doi.startswith("10.1080/"):
        candidates.append((f"https://www.tandfonline.com/doi/full/{encoded}", "taylorfrancis_landing"))
    elif doi.startswith("10.1093/"):
        candidates.append((f"https://academic.oup.com/article/doi/{encoded}", "oxford_landing"))
    elif doi.startswith("10.1177/"):
        candidates.append((f"https://journals.sagepub.com/doi/full/{encoded}", "sage_landing"))
    return candidates


class _ImageBudgetExpired(TimeoutError):
    pass


def _image_client(timeout, deadline, *, follow_redirects=True):
    # HTTPX also runs the request hook on redirects and range probes.
    def cap_timeout(request):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _ImageBudgetExpired()
        request.extensions["timeout"] = httpx.Timeout(min(timeout, remaining)).as_dict()

    options = {"event_hooks": {"request": [cap_timeout]}} if deadline is not None else {}
    return httpx.Client(follow_redirects=follow_redirects, timeout=timeout,
                        headers={"User-Agent": "harness-literature-image/1.0"}, **options)


def fetch_paper_image_url(paper: dict[str, Any], output_dir: str, *, timeout: float = 6.0,
                          ttl: float = 30 * 86400, deadline: float | None = None) -> dict[str, Any]:
    """按网页/CDN策略寻找图片 URL；不下载 PDF，也不改变全文状态。"""
    identity = str(content_key(paper) or paper.get("url") or paper.get("title") or "").strip().lower()
    if not identity:
        return {"status": "unavailable", "url": "", "source": "remote", "method": "none", "reason": "paper_identity_missing"}
    cache_path, cache = _cached_image_urls(output_dir)
    cached = cache.get(identity)
    cached_url = str(cached.get("url", "")) if isinstance(cached, dict) else ""
    doi = _paper_doi(paper)
    rejected = _rejected_archive_images(output_dir, paper, cached, doi)
    cached_blocked = cached_url in rejected or "cover" in cached_url.lower()
    if cached_blocked:
        cache.pop(identity, None)
        cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    if isinstance(cached, dict) and cached_url and not cached_blocked and time.time() - float(cached.get("ts", 0)) < ttl:
        return {"status": "available", "url": cached_url, "source": cached.get("source", "remote_cache"), "method": "cache", "reason": ""}

    candidates: list[tuple[str, str]] = []
    explicit = str(paper.get("image_url") or "").strip()
    if explicit.startswith(("http://", "https://")):
        candidates.append((explicit, "metadata"))
    arxiv = _arxiv_id(paper)
    if arxiv:
        html_url = f"https://arxiv.org/html/{arxiv}"
        candidates.append((html_url, "arxiv_html"))
        for suffix in ("x1.png", "x2.png", "x3.png"):
            candidates.append((f"{html_url}/{suffix}", "arxiv_html"))
    # 已知出版商 CDN：只构造候选 URL，仍必须通过图片魔数/content-type 校验。
    crossref_message: dict[str, Any] = {}
    if doi.startswith(("10.1016/", "10.3389/", "10.1007/", "10.1186/", "10.3390/")):
        try:
            with _image_client(timeout, deadline, follow_redirects=False) as metadata_client:
                metadata_response = metadata_client.get(f"https://api.crossref.org/works/{doi}")
                if metadata_response.status_code < 400:
                    crossref_message = metadata_response.json().get("message", {}) or {}
        except _ImageBudgetExpired:
            return {"status": "deferred", "reason": "image_budget_exhausted"}
        except Exception:
            crossref_message = {}
    if doi.startswith("10.1016/"):
        for pii in crossref_message.get("alternative-id", []) or []:
            pii_text = str(pii).strip()
            if pii_text.startswith("S"):
                # Crossref 对老 Elsevier 记录可能返回 S0301-9322(97)88594-1，
                # 而 CDN 使用去掉标点后的 PII（S0301932297885941）。
                normalized_pii = re.sub(r"[^A-Za-z0-9]", "", pii_text)
                # 不只猜 graphical abstract 的 *_lrg 文件；正文图通常是 gr1.jpg。
                for suffix in ("gr1", "gr2", "gr3", "ga1", "fx1", "ga1_lrg", "gr1_lrg", "fx1_lrg"):
                    candidates.append((f"https://ars.els-cdn.com/content/image/1-s2.0-{normalized_pii}-{suffix}.jpg", "elsevier_cdn"))
    elif doi.startswith("10.3389/"):
        parts = doi.split("/")[-1].split(".")
        if len(parts) >= 2:
            journal, article_id = parts[0], parts[-1]
            volume = str(crossref_message.get("volume") or "")
            for stem in ([f"{journal}-{volume}-{article_id}"] if volume else []) + [f"{journal}-{article_id}"]:
                for figure in ("g001", "g002", "g003"):
                    candidates.append((f"https://www.frontiersin.org/files/Articles/{article_id}/xml-images/{stem}-{figure}.webp", "frontiers_cdn"))
    elif doi.startswith(("10.1007/", "10.1186/")):
        page = str(crossref_message.get("page") or "").split("-")[0] or str(crossref_message.get("article-number") or "")
        if page:
            suffix = doi.split("/")[-1].replace("/", "%2F")
            journal = suffix.split("-")[0]
            year = str(paper.get("year") or crossref_message.get("published", {}).get("date-parts", [[""]])[0][0] or "")
            candidates.append((f"https://media.springernature.com/lw685/springer-static/image/art%3A{doi.replace('/', '%2F')}/MediaObjects/{journal}_{year}_{page}_Fig1_HTML.png", "springer_cdn"))
    elif doi.startswith("10.3390/"):
        volume = str(crossref_message.get("volume") or "")
        page = str(crossref_message.get("page") or "").split("-")[0]
        if volume and page:
            journal = str((crossref_message.get("container-title") or [""])[0]).lower().replace(" ", "-")
            if journal:
                candidates.append((f"https://pub.mdpi-res.com/{journal}/{journal}-{volume.zfill(2)}-{page.zfill(5)}/article_deploy/html/images/{journal}-{volume.zfill(2)}-{page.zfill(5)}-g001.png", "mdpi_cdn"))

    landing = str(paper.get("url") or "").strip()
    doi_value = str(paper.get("doi") or "").strip()
    # OpenAlex 的 url 通常只是 openalex.org/W... 记录页，不是出版社论文页。
    # 有 DOI 时优先走 DOI 跳转，让出版社 landing page 暴露图注/og:image；
    # OpenAlex 是索引站；其页面的社交分享图是站点标志，不能作为论文图片。
    is_openalex_record = str(paper.get("source") or "").lower() == "openalex" or "openalex.org/" in landing.lower()
    if doi_value and (is_openalex_record or not landing):
        candidates.append((f"https://doi.org/{doi_value}", "doi_landing_page"))
    candidates.extend(_publisher_page_candidates(paper, doi_value.lower()))
    if landing.startswith(("http://", "https://")) and "openalex.org/" not in landing.lower():
        candidates.append((landing, "landing_page"))

    failure_reasons: list[str] = []
    try:
        with _image_client(timeout, deadline) as client:
            for url, method in candidates:
                try:
                    is_html = method in {"arxiv_html", "landing_page", "doi_landing_page", "aps_landing", "aip_landing", "iop_landing", "taylorfrancis_landing", "oxford_landing", "sage_landing"} and not url.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif"))
                    if is_html:
                        response = client.get(url)
                        reason = _response_failure_reason(response) if response.status_code >= 400 else ""
                        if reason:
                            failure_reasons.append(reason)
                            continue
                        if "text/html" not in (response.headers.get("content-type") or ""):
                            failure_reasons.append("invalid_landing_response")
                            continue
                        html = response.text[:2_000_000]
                        if challenge_page(html):
                            failure_reasons.append("captcha_or_anti_bot")
                            continue
                        groups, owner = _article_image_candidates(html, str(response.url), doi)
                        if not groups:
                            failure_reasons.append("no_image_metadata")
                            continue
                        image_url = ""
                        for candidate in (variant for group in groups[:8] for variant in group):
                            verified, reason = _verify_image_url_detailed(client, candidate, owner, rejected_urls=rejected)
                            if verified:
                                image_url = candidate
                                break
                            failure_reasons.append(reason)
                        if not image_url:
                            continue
                        result = {"status": "available", "url": image_url, "source": "arxiv_html" if method == "arxiv_html" else "landing_page", "method": "html_meta_or_img", "reason": ""}
                        cache[identity] = {"url": image_url, "source": result["source"], "ts": time.time()}
                        cache_path.parent.mkdir(parents=True, exist_ok=True)
                        cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
                        return result
                    for candidate in filter(None, (_springer_full_figure(url), url)):
                        verified, reason = _verify_image_url_detailed(client, candidate, doi, rejected_urls=rejected)
                        if verified:
                            url = candidate
                            break
                        failure_reasons.append(reason)
                    else:
                        continue
                    result = {"status": "available", "url": url, "source": method, "method": "direct_url", "reason": ""}
                    cache[identity] = {"url": url, "source": method, "ts": time.time()}
                    cache_path.parent.mkdir(parents=True, exist_ok=True)
                    cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
                    return result
                except _ImageBudgetExpired:
                    return {"status": "deferred", "reason": "image_budget_exhausted"}
                except httpx.TimeoutException:
                    failure_reasons.append("network_timeout")
                except httpx.HTTPError:
                    failure_reasons.append("network_error")
                except Exception:
                    failure_reasons.append("network_error")
    except httpx.TimeoutException:
        failure_reasons.append("network_timeout")
    except httpx.HTTPError:
        failure_reasons.append("network_error")
    if not candidates:
        primary = "publisher_rule_miss"
    elif failure_reasons:
        priority = ("captcha_or_anti_bot", "http_403", "http_429", "network_timeout", "network_error", "http_5xx", "http_error", "invalid_image_response", "no_image_metadata", "invalid_landing_response")
        primary = next((item for item in priority if item in failure_reasons), failure_reasons[-1])
    else:
        primary = "publisher_rule_miss"
    return {"status": "unavailable", "url": "", "source": "remote", "method": "tried_html_and_direct", "reason": primary, "failure_reasons": sorted(set(failure_reasons))}



def materialize_image_url(remote: dict[str, Any], output_dir: str, paper: dict[str, Any], *, timeout: float = 12.0,
                          image_subdir: str = "images", deadline: float | None = None) -> dict[str, Any]:
    """把已验证的远程图片下载到本地图片目录，并保留原 URL。"""
    url = str(remote.get("url") or "").strip()
    if not url:
        return {"status": "unavailable", "reason": "remote_url_missing", "url": url}
    doi = _paper_doi(paper)
    if reason := image_url_rejection_reason(url, paper_doi=doi):
        return {"status": "unavailable", "reason": reason, "url": url}
    identity = "|".join(str(paper.get(key) or "").strip().lower() for key in ("doi", "url", "title"))
    image_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]
    try:
        with _image_client(timeout, deadline) as client:
            response = client.get(url)
        reason = image_url_rejection_reason(str(response.url), paper_doi=doi) or image_bytes_rejection_reason(response.content)
        if reason:
            return {"status": "unavailable", "reason": reason, "url": url}
        if response.status_code >= 400 or not _is_image_response(response) or len(response.content) < 256:
            return {"status": "unavailable", "reason": f"download_invalid:{response.status_code}", "url": url}
        content_type = (response.headers.get("content-type") or "").lower()
        suffix = ".jpg" if "jpeg" in content_type or response.content[:3] == b"\xff\xd8\xff" else ".webp" if "webp" in content_type else ".gif" if "gif" in content_type else ".png"
        target_dir = Path(output_dir) / image_subdir
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / f"{image_id}_remote{suffix}"
        target.write_bytes(response.content)
        digest = hashlib.sha256(response.content).hexdigest()
        return {"status": "available", "path": str(target.resolve()), "url": url, "source": remote.get("source", "remote"), "method": remote.get("method", ""), "sha256": digest, "bytes": len(response.content), "reason": ""}
    except _ImageBudgetExpired:
        return {"status": "deferred", "reason": "image_budget_exhausted"}
    except Exception as exc:
        return {"status": "unavailable", "reason": f"download_failed:{type(exc).__name__}", "url": url}


def captioned_pdf_bitmap(document, *, max_pages: int, min_width: int, min_height: int,
                         max_page_fraction: float) -> bytes | None:
    """Crop a displayed bitmap with its own nearby caption, preserving PDF masks and orientation."""
    import fitz

    best_score = None
    best_region = None
    for page_number in range(min(len(document), max_pages)):
        page = document[page_number]
        # Coordinates from text blocks and image info are unrotated PDF page coordinates.
        bounds = page.rect * page.derotation_matrix
        blocks = page.get_text("blocks", flags=0)
        text_length = sum(len(block[4].strip()) for block in blocks)
        captions = []
        for block in blocks:
            text = " ".join(block[4].split())
            toc_graphic = text_length < 160 and text.lower() in {"table of contents", "toc graphic"}
            label = re.match(r"^(?:fig(?:ure)?\.?\s*\d+[a-z]?|图\s*\d+|scheme\s+\d+)\b", text, re.I)
            if label and re.match(
                r"\s+(?:shows?|illustrates?|depicts?|demonstrates?|presents?|is|was)\b", text[label.end():], re.I,
            ):
                continue  # A body paragraph referring to a figure can also sit next to a bitmap.
            if label or toc_graphic or text.lower().startswith("graphical abstract"):
                captions.append((fitz.Rect(block[:4]), text))
        if not captions:
            continue
        for info in page.get_image_info():
            box = fitz.Rect(info["bbox"]) & bounds
            width, height = info["width"], info["height"]
            if (min(width, box.width) < min_width or min(height, box.height) < min_height
                    or box.get_area() > bounds.get_area() * max_page_fraction):
                continue
            for caption_box, caption in captions:
                x_overlap = min(box.x1, caption_box.x1) - max(box.x0, caption_box.x0)
                gap = max(caption_box.y0 - box.y1, box.y0 - caption_box.y1)
                if x_overlap < min(24, caption_box.width / 2) or gap < -4 or gap > 42:
                    continue
                caption_score, _ = _caption_score(caption, 0)
                # Break ties by proximity and on-page size, retaining the first figure in a tie.
                score = (caption_score, -max(gap, 0), box.get_area())
                if best_score is None or score > best_score:
                    best_score = score
                    best_region = page_number, box, width, height

    if best_region is None:
        return None
    page_number, box, width, height = best_region
    page = document[page_number]
    scale = min(width / box.width, height / box.height, 1600 / max(box.width, box.height))
    pixmap = page.get_pixmap(clip=box * page.rotation_matrix, matrix=fitz.Matrix(scale, scale), alpha=False)
    return pixmap.tobytes("png")


def extract_representative_image(pdf_path: str, output_dir: str, paper: dict[str, Any], *, max_pages: int | None = None, min_score: int = 20, deadline: float | None = None, image_subdir: str = "images") -> dict[str, Any]:
    """Extract the best embedded figure from the PDF.

    By default all pages are scanned. ``max_pages`` remains available for
    callers that deliberately want a bounded probe; the archive path still
    has its overall deadline so long papers cannot run indefinitely.
    """
    path = Path(pdf_path)
    if not path.exists():
        return _unavailable("pdf_missing")
    try:
        with path.open("rb") as stream:
            if stream.read(5) != b"%PDF-":
                return _unavailable("invalid_pdf_header")
    except OSError:
        return _unavailable("pdf_unreadable")
    try:
        import fitz
        from PIL import Image
    except Exception as exc:  # pragma: no cover
        return _unavailable(f"image_dependency_missing:{type(exc).__name__}")
    try:
        document = fitz.open(str(path))
    except Exception as exc:
        return _unavailable(f"pdf_open_failed:{type(exc).__name__}")
    candidates: list[dict[str, Any]] = []
    try:
        page_limit = len(document) if max_pages is None else min(max_pages, len(document))
        for page_number in range(page_limit):
            if deadline is not None and time.monotonic() >= deadline:
                break
            page = document[page_number]
            page_text = page.get_text("text") or ""
            image_infos = page.get_images(full=True)
            for image_index, image_info in enumerate(image_infos):
                try:
                    if deadline is not None and time.monotonic() >= deadline:
                        break
                    raw = document.extract_image(image_info[0])
                    image = Image.open(io.BytesIO(raw["image"])).convert("RGB")
                    visual = _visual_score(image)
                    caption, label = _caption_score(page_text, image_index, len(image_infos))
                    # 首页小图且没有 Figure/Fig/图注或模型关键词，通常是出版社 logo、期刊标志或装饰图。
                    # 大尺寸 graphical abstract 仍允许保留；正文页正常按视觉+图注评分。
                    frontmatter = page_number == 0 and image.width < 400 and image.height < 300
                    has_figure_context = bool(label) or any(term in page_text.lower() for term in _MODEL_TERMS)
                    if frontmatter and not has_figure_context:
                        continue
                    total = visual["score"] + caption
                    if total >= min_score:
                        candidates.append({"image": image.copy(), "page": page_number + 1, "figure_label": label, "score": total, "width": visual["width"], "height": visual["height"]})
                except Exception:
                    continue
    finally:
        document.close()
    if not candidates:
        return _unavailable("no_eligible_embedded_figure")
    best = max(candidates, key=lambda item: item["score"])
    target_dir = Path(output_dir) / image_subdir
    target_dir.mkdir(parents=True, exist_ok=True)
    image_path = target_dir / f"{_paper_image_id(paper)}_representative.png"
    try:
        best["image"].save(image_path, format="PNG", optimize=True)
        digest = hashlib.sha256(image_path.read_bytes()).hexdigest()
    except Exception as exc:
        return _unavailable(f"image_write_failed:{type(exc).__name__}")
    return {"schema_version": IMAGE_SCHEMA_VERSION, "status": "extracted", "path": str(image_path.resolve()), "source": "pdf", "page": best["page"], "figure_label": best["figure_label"], "score": best["score"], "width": best["width"], "height": best["height"], "sha256": digest, "reason": ""}


def extract_paper_image(paper: dict[str, Any], output_dir: str, *, max_pages: int | None = None, deadline: float | None = None, image_subdir: str = "images") -> dict[str, Any]:
    """Return image metadata for one archived paper without affecting full text."""
    pdf_path = str(paper.get("pdf_path") or "").strip()
    if not pdf_path:
        return _unavailable("no_local_pdf")
    return extract_representative_image(pdf_path, output_dir, paper, max_pages=max_pages, deadline=deadline, image_subdir=image_subdir)
