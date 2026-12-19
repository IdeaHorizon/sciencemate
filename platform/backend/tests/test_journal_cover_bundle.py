import hashlib
import io
import json
import os
import time

from PIL import Image
import pytest

from app.services.feed import journal_cover_bundle as bundle
from app.services.feed import journal_cover_browser as browser
from app.services.feed import journal_cover_inventory as inventory
from app.services.feed import journal_covers as covers


@pytest.fixture
def shipped(tmp_path, monkeypatch):
    cache, assets, runtime = (tmp_path / n for n in ("export-cache", "assets", "empty-runtime"))
    cache.mkdir(); runtime.mkdir()
    monkeypatch.setattr(bundle, "bundle_dir", lambda: assets)
    monkeypatch.setattr(covers, "cache_dir", lambda: runtime)
    journal = covers.Journal("Portable Journal", ("1234-5679",), "Publisher")
    stream = io.BytesIO()
    Image.new("RGB", (720, 1024), "navy").save(stream, format="PNG")
    body = stream.getvalue()
    (cache / f"{journal.key}.image").write_bytes(body)
    covers._write(cache / f"{journal.key}.json", {
        "status": "available", "journal": journal.name, "issns": journal.issns,
        "publisher": journal.publisher, "content_type": "image/png",
        "checked_at": time.time(), "sha256": hashlib.sha256(body).hexdigest(),
        "image_url": "https://publisher.test/cover.png?token=PRIVATE_TOKEN",
        "source": "https://username:PRIVATE_PASSWORD@publisher.test/journal?session=PRIVATE_SESSION",
        "cookie": "PRIVATE_COOKIE", "local_path": "/private/cache",
    })
    covers._write(cache / "browser-config.json", {"credential": "PRIVATE_BROWSER"})
    result = bundle.export(cache, assets)
    return journal, body, result


def test_export_contains_only_public_metadata_and_small_images(shipped):
    journal, _, result = shipped
    assert result["journals"] == result["images"] == 1
    assert result["skipped"] == 0
    manifest = (bundle.bundle_dir() / "manifest.json").read_text()
    assert "PRIVATE_" not in manifest
    assert "/private/cache" not in manifest
    assert not (bundle.bundle_dir() / "browser-config.json").exists()
    entry = bundle.metadata(journal.key)
    assert entry["source"] == "https://publisher.test/journal"
    assert entry["width"] <= 360 and entry["height"] <= 512
    with Image.open(io.BytesIO(bundle.read(journal.key)[0])) as image:
        assert image.format == "WEBP"


def test_fresh_install_can_serve_cover_without_network_or_browser(shipped, monkeypatch):
    journal, _, _ = shipped
    monkeypatch.setattr(covers, "identify", lambda item: journal)
    monkeypatch.setattr(covers, "_schedule", lambda item: pytest.fail("fresh install tried network"))
    asset, pending = covers.get_or_schedule(object())
    assert asset and asset[1] == "image/webp" and not pending
    assert list(covers.cache_dir().iterdir()) == []
    assert not covers.needs_refresh(journal)
    assert not browser.due(journal)
    assert inventory.write_report([journal], running=False)["available"] == 1


def test_newer_runtime_cover_takes_priority_over_shipped_cover(shipped, monkeypatch):
    journal, body, _ = shipped
    monkeypatch.setattr(covers, "identify", lambda item: journal)
    covers.save_cover(journal, (body, {"sha256": hashlib.sha256(body).hexdigest(),
                                     "content_type": "image/png"}), "https://publisher.test", method="test")
    assert covers.get_or_schedule(object()) == ((body, "image/png"), False)


def test_corrupt_or_unsafe_bundle_asset_is_not_served(shipped):
    journal, _, _ = shipped
    entry = bundle.metadata(journal.key)
    (bundle.bundle_dir() / entry["file"]).write_bytes(b"corrupt")
    assert bundle.read(journal.key) is None
    path = bundle.bundle_dir() / "manifest.json"
    value = json.loads(path.read_text())
    value["journals"][journal.key]["file"] = "../../private-file"
    covers._write(path, value)
    assert not bundle.metadata(journal.key)


def test_editor_headshots_are_removed_from_saved_covers_and_exports(shipped):
    journal, body, _ = shipped
    portrait = "https://mdpi-res.com/data/editors/editor_123.png"
    for root in (covers.cache_dir(), covers.cache_dir().parent / "export-cache"):
        record = {
            "journal": journal.name, "issns": journal.issns, "status": "available",
            "sha256": hashlib.sha256(body).hexdigest(), "image_url": portrait,
            "content_type": "image/png",
        }
        covers._write(root / f"{journal.key}.json", record)
        (root / f"{journal.key}.image").write_bytes(body)
    path = bundle.bundle_dir() / "manifest.json"
    data = json.loads(path.read_text())
    data["journals"][journal.key]["image_url"] = portrait
    covers._write(path, data)
    assert not covers.metadata(journal)
    assert bundle.read(journal.key) is None
    result = bundle.export(covers.cache_dir().parent / "export-cache", bundle.bundle_dir())
    assert result["journals"] == result["images"] == 0
    assert result["skipped"] == 1
    assert not list((bundle.bundle_dir() / "images").glob("*.webp"))


def test_cover_parser_ignores_portraits_and_image_sizing_classes():
    journal = covers.Journal("Portable Journal", (), "Publisher")
    parser = covers._HomepageCovers(journal, "https://publisher.test/portable")
    parser.feed('<img class="object-cover" src="/profile.png" alt="">'
                '<img class="cover" src="/data/editors/editor_123.png">'
                '<img class="cover" src="/staff.png" alt="Editor in Chief">'
                '<img class="object-cover" src="/cover.png" alt="Journal cover">')
    assert parser.images == ["https://publisher.test/cover.png"]


def test_publisher_icon_is_rejected_by_content_even_at_a_cover_url(shipped, monkeypatch):
    journal, body, _ = shipped
    digest = hashlib.sha256(body).hexdigest()
    monkeypatch.setattr(covers, "_JOURNAL_ICONS", {digest})
    url = "https://publisher.test/journal_cover"
    assert covers.validate_image(body, "image/png", url) is None
    assert bundle.read(journal.key) is None
    assert not covers.invalid_cached_cover({"image_url": url, "sha256": "replacement"})


def test_only_public_pdf_page_number_survives_url_sanitization():
    base = "https://publisher.test/catalogue.pdf"
    assert bundle.public_url(base + "?token=private#page=59") == base + "#page=59"
    assert bundle.public_url(base + "#page=59&session=private") == base


def test_publisher_journal_link_keeps_only_the_public_title_identifier():
    url = "https://www.tandfonline.com/action/journalInformation?journalCode=sinq20&token=private"
    assert bundle.public_url(url) == "https://www.tandfonline.com/journals/sinq20"
    assert bundle.public_url(url.replace("sinq20", "../../other")) == url.split("?")[0]


@pytest.mark.asyncio
async def test_mdpi_homepage_uses_labeled_cover_of_linked_journal_issue(monkeypatch):
    import httpx
    home = "https://www.mdpi.com/journal/batteries"
    expected = "https://mdpi-res.com/data/covers/batteries/big_cover-batteries-v12-i11.png"
    pages = {
        home: '<title>Batteries</title><a href="/2313-0105/12/12"></a><a href="/2313-0105/12/11"></a>'
              '<a href="/1996-1944/99/99"></a><img class="object-cover" src="/data/editors/editor_23.png">',
        "https://www.mdpi.com/2313-0105/12/12": '<title>Batteries current issue</title>',
        "https://www.mdpi.com/2313-0105/12/11":
            f'<img alt="Journal Issue Cover Image" src="{expected.replace("i11", "i10")}">'
            f'<img alt="Journal Issue Cover Image" src="{expected.replace("batteries", "materials")}">'
            f'<img alt="Journal Issue Cover Image" src="{expected}">',
    }
    async def fetch(client, url):
        return httpx.Response(200, text=pages[url], request=httpx.Request("GET", url))
    monkeypatch.setattr(covers, "_get_public", fetch)
    journal = covers.Journal("Batteries", ("2313-0105",), "MDPI", home)
    assert await covers._homepage_candidates(journal, None) == [(expected, "https://www.mdpi.com/2313-0105/12/11")]
    volume = "https://www.mdpi.com/2313-0105/12"
    pages[home] += '<a href="/2313-0105/12">Volume 12</a>'
    pages[volume] = (f'<img alt="Volume 12, Issue 10" src="{expected.replace("i11", "i10")}">'
                     f'<img alt="Volume 12, Issue 11" src="{expected}">'
                     f'<img alt="Volume 12, Issue 12" src="{expected}">')
    assert await covers._homepage_candidates(journal, None) == [(expected, volume)]


def test_atomic_manifest_replacement_with_the_same_mtime_is_reloaded(shipped):
    journal, _, _ = shipped
    path = bundle.bundle_dir() / "manifest.json"
    assert bundle.metadata(journal.key)
    before = path.stat()
    value = json.loads(path.read_text())
    filename = value["journals"][journal.key]["file"]
    value["journals"][journal.key]["file"] = "../" + "x" * (len(filename) - 3)
    covers._write(path, value)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.stat().st_size == before.st_size
    assert path.stat().st_mtime_ns == before.st_mtime_ns
    assert not bundle.metadata(journal.key)


def test_export_corrects_legacy_issn_union_even_when_cover_bytes_unchanged(shipped, monkeypatch):
    from types import SimpleNamespace
    from nodes.literature.tools import journal_metrics

    old, _, _ = shipped
    export_dir = covers.cache_dir().parent / "export-cache"
    record_path = export_dir / f"{old.key}.json"
    data = covers._read(record_path)
    second = "2345-6787"
    data.update(issns=[*old.issns, second], homepage="https://publisher.test/old")
    covers._write(record_path, data)
    covers._write(record_path.with_suffix(".source.json"),
                  {"homepage": data["homepage"], "issns": old.issns})
    bundle.export(export_dir, bundle.bundle_dir())
    assert bundle.metadata(old.key)["issns"] == list(old.issns)
    monkeypatch.setattr(journal_metrics, "lookup_journal_metrics", lambda *a, **k: {})
    monkeypatch.setattr(inventory, "candidate_index", lambda: {})
    item = SimpleNamespace(kind="paper", venue=old.name, extra={"issn": second})
    assert covers.identify(item).key != old.key
    monkeypatch.setattr(covers, "_schedule", lambda journal: None)
    assert covers.get_or_schedule(item)[0] is None
    assert covers.get_or_schedule(SimpleNamespace(kind="paper", venue=old.name, extra={"issn": old.issns[0]}))[0]


def test_offlist_name_only_card_cannot_use_a_real_bundled_cover(shipped, monkeypatch):
    from types import SimpleNamespace
    from nodes.literature.tools import journal_metrics

    journal, _, _ = shipped
    assert bundle.read(journal.key)
    monkeypatch.setattr(journal_metrics, "lookup_journal_metrics", lambda *a, **kw:
                        {"journal": journal.name, "issn": journal.issns[0]})
    monkeypatch.setattr(inventory, "candidate_index", lambda: {})
    item = SimpleNamespace(kind="paper",venue=journal.name,extra={})
    assert covers.get_or_schedule(item) == (None, False)
    monkeypatch.setattr(inventory, "candidate_index", lambda: {covers.journal_key(journal.name):journal})
    item.venue = "Another off-list name"
    assert covers.get_or_schedule(item) == (None, False)
    assert not list(covers.cache_dir().iterdir())


@pytest.mark.parametrize("explicit", [False, True])
def test_cover_inventory_and_harvester_share_the_selected_map(tmp_path, monkeypatch, explicit):
    from app.config import settings
    from app.services.literature_harvester import _journal_targets

    root = tmp_path / "payload" / "harness"
    (root / "docs").mkdir(parents=True)
    monkeypatch.setattr(settings, "harness_root", str(root))
    monkeypatch.delenv("HARNESS_JOURNAL_DOMAIN_MAP", raising=False)
    mapping = root / "docs/xiaohongshu_journal_map.tsv"
    if explicit:
        mapping = tmp_path / "override.tsv"
        monkeypatch.setenv("HARNESS_JOURNAL_DOMAIN_MAP", str(mapping))
    name = "Example Journal for Packaged Runtime Checks"
    mapping.write_text(f"journal_name\t二级学科代码\n{name}\t010101\n", encoding="utf-8")
    inventory.candidate_index.cache_clear()
    try:
        assert any(t["journal"] == name for t in _journal_targets(required=True).values())
        assert inventory.candidate_index()[covers.journal_key(name)].name == name
    finally:
        inventory.candidate_index.cache_clear()
