"""Reject known website UI assets at collection, cache and serving boundaries."""
from __future__ import annotations

import hashlib
import re
from urllib.parse import unquote, urlsplit

from .literature_identity import normalize_doi


# Confirmed cached website assets, not perceptual similarity to scientific plots.
KNOWN_UI_IMAGE_HASHES = {
    "308a47a0cf2eb75fe02b6c66e8e86e1f7cfb1e730282570f318b1b4929558cb2": "captcha_or_anti_bot",
    "655ba6113c02073ef097cb5944d0675ec22a15eec9dd9ab98d22bd1c22474c41": "website_brand_asset",
}


# These files were served as article figures. Size only selects files for a
# full hash check after a partial HTTP response. It never rejects an image.
_CONFIRMED_SITE_IMAGES = (
    # SHA-256, file size, rejection reason
    ("664c4085fc1111ba14efbc65c3b09ed81190509c81954afe321bbe495e8f270f", 9335, "website_brand_asset"),  # arXiv funder
    ("ecd571cf5b1ade93bbd26ddb52e0411237c48ab4f703cb22e89f7e73b71934e3", 170121, "website_advertisement"),  # DBpia
    ("f42cd2cd87180ac3a65b14cd2158447ad2e11d31e8d1707d28adff726d71e748", 2079662, "website_brand_asset"),  # nanoGe event
    ("15aa001f940852a4e77dc62aa85c027dd6abc85da2607da88a541bb4ca6654ec", 16814, "website_ui_asset"),  # NetEase app code
    ("ca917160c0ddfee965bc1ec2122b6965a3130cb1279e8449670b6f3db79a7057", 9568, "website_brand_asset"),  # SMM
    ("9705f77f5edf2dff8cb44854555722df57992ec450f79fdac48abc8bd87c82b0", 378493, "website_brand_asset"),  # ECUST template
    ("a7e74bcb7b49ef16cf217d7ce6fa6a245c966f7a5e0486ff4bf9934bb9dd1c9a", 1355905, "website_brand_asset"),  # SIGS template
    ("897f7ac659502306472c03809fcadaf825b0d659419310f12e53108235e07467", 126239, "website_advertisement"),  # Leiphone
    ("772ff15828f66df712bfe40d1dc893245f5917f146727c5d4ef1ba2c9b53e269", 3737, "website_ui_asset"),  # journal ISSN
    ("8e871b22a18010be7f872b6e682db5eb149e91ddac642ab01d5b9a3e648e747a", 18446, "website_brand_asset"),  # CAS masthead
    ("fa8963f56f9a6d8dc43d477d7388bf440ac880edd687148e57c87bd767882817", 2525, "website_ui_asset"),  # Book118 app
    ("33e466d09684b108eb6961cc7f343ee10308fe2f481b073b177523c91d9057ab", 15161, "website_ui_asset"),  # XMU social account
    ("74ae9e26f58804ce23ea61c95ac3e428497106c8f57af9f089369d699fbda807", 33509, "website_brand_asset"),  # Contrimetric
)
KNOWN_UI_IMAGE_HASHES.update({digest: reason for digest, _, reason in _CONFIRMED_SITE_IMAGES})
_KNOWN_UI_IMAGE_SIZES = frozenset(size for _, size, _ in _CONFIRMED_SITE_IMAGES)

# Scope known UI files to the host and path. Other files on the same CDN can be article images.
_KNOWN_SITE_URLS = {
    ("www.nanoge.org", "/img/icono_200_2.png"): "website_brand_asset",
    ("www.nanoge.org", "/static/events/905509be52e5f69b535a058c85f201e961a141b5"): "website_brand_asset",
    ("imgqn.smm.cn", "/production/admin/company/swjpn20221108151927.png"): "website_brand_asset",
    ("1.bp.blogspot.com", "/-lp3znnn0eqo/ybs0odpzjoi/aaaaaaaaxng/ygp67-lfjl86rz9v9rxsc2n-e7wwve_xacncbgasyhq/"
     "w292-h127/barcode_2809115900.png"): "website_ui_asset",
    ("www.cas.cn", "/images/dsb01_20251217.png"): "website_brand_asset",
    ("img.book118.com", "/sr1/m00/06/1a/wkh2amaxcxeifgmvaaaj3v1ih_qaacgfwbrxqqaaan1226.png"): "website_ui_asset",
    ("chem.xmu.edu.cn", "/dfiles/11257/images/chemwx.gif"): "website_ui_asset",
    ("www.sciltp.com", "/static/images/cq0f5dvr.png"): "website_brand_asset",
}


def may_have_known_ui_image_size(size: int) -> bool:
    return size in _KNOWN_UI_IMAGE_SIZES


def springer_figure_doi(url: str) -> str:
    """Read the article owner encoded in a Springer Nature figure URL, when present."""
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return ""
    if parts.hostname != "media.springernature.com":
        return ""
    match = re.search(
        r"/springer-static/image/art:(10\.\d{4,9}/[^?#\s]+?)/mediaobjects/",
        unquote(parts.path), re.I,
    )
    return match.group(1).casefold() if match else ""


def image_url_rejection_reason(url: str, *, paper_doi: str = "") -> str:
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return "malformed_image_url"
    host = (parts.hostname or "").lower()
    path = unquote(parts.path).lower()
    if paper_doi and host == "media.springernature.com":
        expected = normalize_doi(unquote(str(paper_doi)))
        owner = springer_figure_doi(url)
        if owner and re.fullmatch(r"10\.\d{4,9}/[^\s?#]+", expected) and owner != expected:
            return "foreign_article_image"
    if any(host == domain or host.endswith("." + domain) for domain in (
        "perfdrive.com", "hcaptcha.com", "recaptcha.net",
    )) or re.search(r"(?:^|[/_.-])(?:captcha|recaptcha|hcaptcha)(?:[/_.-]|$)", path):
        return "captcha_or_anti_bot"
    if "/cdn-cgi/challenge-platform/" in path:
        return "captcha_or_anti_bot"
    if reason := _KNOWN_SITE_URLS.get((host, path)):
        return reason
    if (host == "arxiv.org" or host.endswith(".arxiv.org")) and (
        path.startswith("/static/") and "/images/funders/" in path
    ):
        return "website_brand_asset"
    if host.endswith(".126.net") and "/include/common_nav/" in path:
        return "website_ui_asset"
    if ((host == "nurimedia-upload.s3.ap-northeast-2.amazonaws.com" and path.startswith("/service/banner/"))
            or (host == "static.leiphone.com" and path.startswith("/uploads/new/banner/"))):
        return "website_advertisement"
    if "/_upload/tpl/" in path and re.search(r"/images/(?:info|list)[_-]banner\.(?:jpe?g|png|webp)$", path):
        return "website_brand_asset"
    if any(token in path for token in (
        "/brand-assets/", "/branding/", "/site-assets/", "openalex-mark",
    )):
        return "website_brand_asset"
    if re.search(
        r"(?:^|[/_.-])(?:logo|favicon|avatar|sprite|placeholder|spinner|loading|"
        r"loader|cookie|icon|journal-cover)(?:[/_.-]|$)",
        re.sub(r"no[-_]logo", "", path),
    ):
        return "website_ui_asset"
    return ""


def image_record_rejection_reason(image: dict, *, paper_doi: str = "") -> str:
    if not isinstance(image, dict):
        return ""
    return image_url_rejection_reason(image.get("url", ""), paper_doi=paper_doi) or KNOWN_UI_IMAGE_HASHES.get(
        str(image.get("sha256") or ""), "",
    )


def image_record_needs_replacement(image: dict, *, paper_doi: str = "") -> bool:
    """Only a selected, rejected figure should re-enter the repair queue."""
    if not isinstance(image, dict) or image.get("status") not in (None, "", "available", "extracted"):
        return False
    if image.get("fallback") == "title_card" or image.get("method") == "title_card":
        return False
    return bool(image_record_rejection_reason(image, paper_doi=paper_doi))


def image_bytes_rejection_reason(content: bytes) -> str:
    return KNOWN_UI_IMAGE_HASHES.get(hashlib.sha256(content).hexdigest(), "")


def challenge_page(html: str) -> bool:
    """Check challenge-page identity, not incidental CAPTCHA mentions in a paper."""
    title = re.search(r"<title\b[^>]*>(.*?)</title\s*>", html, re.I | re.S)
    if title and re.search(
        r"just a moment|access denied|robot check|human verification|"
        r"verify you are human|checking your browser|request rejected|"
        r"pardon our interruption|security check",
        title.group(1), re.I,
    ):
        return True
    return bool(re.search(
        r"""(?:src|action)=["'][^"']*(?:captcha\.perfdrive\.com|/cdn-cgi/challenge-platform/)""",
        html, re.I,
    ) and not re.search(r"""name=["']citation_(?:title|doi)["']""", html, re.I))
