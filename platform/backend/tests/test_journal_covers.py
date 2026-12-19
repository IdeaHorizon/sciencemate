import asyncio
import hashlib
import io
import time
from functools import lru_cache
from types import SimpleNamespace

import httpx
from PIL import Image
import pytest

from app.services.feed import journal_covers as covers
from app.services.feed import journal_cover_inventory as inventory
from app.services.feed import link_preview


@pytest.fixture(autouse=True)
def isolated_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(covers, "cache_dir", lambda: tmp_path)
    inventory.candidate_index.cache_clear()
    yield
    inventory.candidate_index.cache_clear()


def bitmap(size=(150, 200)):
    output = io.BytesIO()
    Image.new("RGB", size, "navy").save(output, format="PNG")
    return output.getvalue()


def test_inventory_covers_all_pools_and_merges_repeat_mapping(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    docs.mkdir()
    monkeypatch.setattr(inventory.settings, "harness_root", str(tmp_path))
    monkeypatch.delenv("HARNESS_JOURNAL_DOMAIN_MAP", raising=False)
    monkeypatch.delenv("HARNESS_CAS_Q1_Q2_JOURNALS", raising=False)
    (docs / "cas_q1_q2_journals.tsv").write_text(
        "journal_name\tissn\nJournal One\t1234-5678\n", encoding="utf-8")
    (docs / "xiaohongshu_journal_map.tsv").write_text(
        "journal_name\tissn\nJournal Two\t2345-6789\nJournal Two\t3456-7890\n", encoding="utf-8")
    (docs / "xiaohongshu_generic_journal_pool.tsv").write_text(
        "journal_name\nJournal Three\n", encoding="utf-8")
    journals = list(inventory.candidate_index().values())
    assert {j.name for j in journals} == {"Journal One", "Journal Two", "Journal Three"}
    assert next(j for j in journals if j.name == "Journal Two").issns == ("2345-6789", "3456-7890")


def test_source_match_requires_identifier_or_exact_name():
    journal = covers.Journal("Optics Express", ("1094-4087",), "")
    wrong = {"display_name": "Biomedical Optics Express", "issn": ["2156-7085"]}
    assert inventory._source_entry(journal, [wrong])["status"] == "unresolved"
    assert inventory._source_entry(journal, [wrong], by_name=True)["status"] == "unresolved"
    right = {"id": "source", "display_name": journal.name, "issn": list(journal.issns),
             "homepage_url": "https://publisher.test/oe", "host_organization_name": "Optica"}
    assert inventory._source_entry(journal, [wrong, right])["source_id"] == "source"


def test_cover_parser_rejects_related_journal_logo_and_challenge_images():
    parser = covers._HomepageCovers(covers.Journal("Example Journal", (), ""), "https://publisher.test/journal")
    parser.feed("""
      <title>Example Journal</title>
      <img alt="Journal cover" src="/journal-cover/example.jpg">
      <img alt="Other unrelated journal cover" src="/cover/other.jpg">
      <img alt="Cover" src="/logo.png">
      <img alt="Cover" src="https://captcha.perfdrive.com/captcha-public/images/ss_captcha.png">
      <img alt="Research figure" src="/figure.jpg">
    """)
    assert parser.images == ["https://publisher.test/journal-cover/example.jpg"]


def test_optica_parser_matches_exact_journal():
    parser = covers._OpticaCovers()
    parser.feed('<img alt="Biomedical Optics Express cover" src="https://opg.optica.org/images/boe.jpg">')
    assert covers.journal_key("Optics Express") not in parser.covers


@pytest.mark.asyncio
async def test_springer_cover_and_thumbnail_share_the_verified_journal_id():
    home = "https://link.springer.com/journal/41929"
    j = covers.Journal("Nature Catalysis", (), "Nature Portfolio", home)
    async with httpx.AsyncClient() as client:
        assert await covers._candidates(j, client) == [
            ("https://media.springernature.com/full/springer-static/cover-hires/journal/41929", home),
            ("https://covers.springernature.com/journals/jpg_width_153_pixels/41929.jpg", home),
        ]
        unrelated = covers.Journal(j.name, (), "Springer", "https://other.example/journal/41929")
        assert await covers._candidates(unrelated, client) == []


def test_nature_issue_image_matches_journal_link_and_volume():
    p = covers._HomepageCovers(covers.Journal("Nature Physics", (), ""), "https://www.nature.com/nphys/")
    root = "https://media.springernature.com/w440/springer-static/cover-hires/journal/41567"
    p.feed(f'<div class="app-latest-issue-row__image"><img src="{root}/22/11" alt="Volume 22 Issue 11">'
           f'<img src="{root}/22/9" alt="Volume 22 Issue 9">'
           f'<img src="{root}/20/1" alt="Volume 22 Issue 11"></div>'
           '<img src="https://media.springernature.com/w440/springer-static/cover-hires/journal/999/22/11" alt="Volume 22 Issue 11">'
           '<a href="/nphys/volumes/22/issues/11"></a><a href="/other/volumes/22/issues/9"></a>')
    assert p.cover_images() == [root + "/22/11"]


def test_old_failed_cache_retries_a_network_timeout_before_a_confirmed_absence():
    old = {"status": "unavailable", "lookup_version": covers.LOOKUP_VERSION,
           "checked_at": time.time() - 3700, "failure_reason": "cover_not_found"}
    assert covers._refresh_due({**old, "attempts": [{"result": "ReadTimeout"}]})
    assert not covers._refresh_due({**old, "attempts": [{"result": "HTTP_403"}]})
    assert not covers._refresh_due(old)


def test_cover_response_without_mime_header_is_verified_by_decoding():
    url = "https://publisher.test/cover"
    for content_type in ("", "application/octet-stream"):
        assert covers.validate_image(bitmap(), content_type, url)[1]["content_type"] == "image/png"
        assert not covers.validate_image(b"<html>not an image</html>", content_type, url)
    assert not covers.validate_image(bitmap(), "text/html", url)


@pytest.mark.asyncio
async def test_temporary_cover_fetch_errors_back_off_then_reset_on_stable_result(monkeypatch):
    j = covers.Journal("Transient journal", (), "", "https://publisher.test/journal")
    async def fail(*args):
        raise httpx.ReadTimeout("timed out")
    monkeypatch.setattr(covers, "_homepage_candidates", fail)
    for failures, hours in ((1, 1), (2, 2)):
        await covers.refresh(j)
        entry = covers.metadata(j)
        assert entry["transient_failures"] == failures
        assert abs(entry["retry_at"] - time.time() - hours * 3600) < 5
    async def missing(*args):
        return []
    monkeypatch.setattr(covers, "_homepage_candidates", missing)
    await covers.refresh(j)
    assert "retry_at" not in covers.metadata(j)


@pytest.mark.asyncio
async def test_cache_reused_across_articles_and_requests_deduplicated(monkeypatch):
    journal = covers.Journal("Journal One", (), "")
    monkeypatch.setattr(covers, "identify", lambda item: journal)
    calls = []
    gate = asyncio.Event()

    async def refresh(value):
        calls.append(value)
        await gate.wait()
        body = bitmap()
        (covers.cache_dir() / f"{value.key}.image").write_bytes(body)
        covers._write(covers.cache_dir() / f"{value.key}.json", {
            "status": "available", "checked_at": time.time(), "content_type": "image/png",
            "sha256": hashlib.sha256(body).hexdigest(),
        })

    monkeypatch.setattr(covers, "refresh", refresh)
    assert covers.get_or_schedule(object()) == (None, True)
    assert covers.get_or_schedule(object()) == (None, True)
    await asyncio.sleep(0)
    assert len(calls) == 1
    gate.set()
    await covers.ensure(journal)
    asset, pending = covers.get_or_schedule(object())
    assert asset == (bitmap(), "image/png")
    assert not pending
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_failed_lookup_has_negative_cache(monkeypatch):
    journal = covers.Journal("Journal One", (), "")
    monkeypatch.setattr(covers, "identify", lambda item: journal)
    covers._write(covers.cache_dir() / f"{journal.key}.json", {
        "status": "unavailable", "checked_at": time.time(), "lookup_version": covers.LOOKUP_VERSION,
    })
    assert covers.get_or_schedule(object()) == (None, False)
    assert not covers.needs_refresh(journal)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["html", "landscape", "captcha", "valid"])
async def test_download_validates_actual_image_and_ui_hash(monkeypatch, kind):
    from shared.contrib import paper_image_policy as policy
    body = b"<html>captcha</html>" if kind == "html" else bitmap((500, 100) if kind == "landscape" else (150, 200))
    if kind == "captcha":
        monkeypatch.setitem(policy.KNOWN_UI_IMAGE_HASHES, hashlib.sha256(body).hexdigest(), "captcha")

    async def public(url):
        pass
    monkeypatch.setattr(link_preview, "_assert_reachable_and_public", public)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(
        200, content=body, headers={"content-type": "image/png"},
    ))) as client:
        result = await covers._download(client, "https://publisher.test/journal-cover.png")
    assert bool(result) == (kind == "valid")


@pytest.mark.asyncio
@pytest.mark.parametrize("has_figure", [True, False])
async def test_api_prioritizes_paper_figure_and_labels_journal_cover(tmp_path, monkeypatch, has_figure):
    from app.api.v1 import feed
    paper = tmp_path / "figure.png"
    paper.write_bytes(bitmap())
    item = SimpleNamespace(id="item", kind="paper", title="Paper", extra={}, domains=[],
                           url="https://doi.org/10.1234/test", image_url="", venue="Journal", source_id=None)
    class DB:
        async def scalar(self, statement):
            return item
    monkeypatch.setattr(feed, "_visible_clause", lambda user: True)
    monkeypatch.setattr(feed, "_local_literature_figure", lambda item: paper if has_figure else None)
    monkeypatch.setattr(feed.thumbnail, "cache_path", lambda item: tmp_path / "absent")
    monkeypatch.setattr(covers, "get_or_schedule", lambda item: ((bitmap(), "image/png"), False))
    response = await feed.get_item_image("item", user=SimpleNamespace(), db=DB())
    assert response.headers["X-Feed-Image-Kind"] == ("paper_figure" if has_figure else "journal_cover")


def test_news_does_not_use_journal_cover():
    assert covers.identify(SimpleNamespace(kind="news", venue="Nature")) is None


@pytest.mark.asyncio
async def test_compressed_homepage_decoded_once(monkeypatch):
    import gzip
    async def public(url):
        pass
    monkeypatch.setattr(link_preview, "_assert_reachable_and_public", public)
    content = b"<title>Example Journal</title><img alt='Journal cover' src='/cover.jpg'>"
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(
        200, content=gzip.compress(content), headers={"content-encoding": "gzip"},
    ))) as client:
        result = await covers._homepage_candidates(covers.Journal(
            "Example Journal", (), "", "https://publisher.test/journal",
        ), client)
    assert result == [("https://publisher.test/cover.jpg", "https://publisher.test/journal")]


@pytest.mark.asyncio
async def test_cached_inventory_skips_fetches_and_reports_off_event_loop(monkeypatch):
    import threading
    from functools import lru_cache
    journals = [covers.Journal(f"Cached Journal {i}", (), "") for i in range(210)]
    monkeypatch.setattr(inventory, "candidate_index", lru_cache()(lambda: {j.key: j for j in journals}))
    monkeypatch.setattr(inventory, "enriched", lambda j: j)
    monkeypatch.setattr(covers, "needs_refresh", lambda j: False)
    async def resolve(items):
        pass
    async def unexpected_fetch(journal):
        pytest.fail("cached cover was fetched again")
    monkeypatch.setattr(inventory, "resolve_sources", resolve)
    monkeypatch.setattr(covers, "ensure", unexpected_fetch)
    main_thread = threading.get_ident()
    reports = []
    def report(items, *, running):
        assert threading.get_ident() != main_thread
        reports.append(running)
        return {"running": running}
    monkeypatch.setattr(inventory, "write_report", report)
    assert await inventory.warm_all() == {"running": False}
    assert reports == [True, False]


def test_homonymous_paper_uses_catalog_issn_and_separate_cover_cache(monkeypatch, tmp_path):
    import json
    import sqlite3
    from app.services.feed import journal_cover_bundle
    from nodes.literature.tools import journal_metrics

    # Exercise a machine with only the older journal's cover available locally.
    monkeypatch.setattr(journal_cover_bundle, "bundle_dir", lambda: tmp_path / "empty-bundle")
    old_ids = ("1748-9237", "1748-9245")
    current_id = "2770-5900"
    old = covers.Journal("Energy Materials", old_ids, "Maney")
    monkeypatch.setattr(inventory, "candidate_index", lru_cache()(lambda: {covers.journal_key(old.name): old}))
    monkeypatch.setattr(covers, "literature_papers_root", lambda: tmp_path)
    monkeypatch.setattr(journal_metrics, "lookup_journal_metrics",
                        lambda *a, **k: {"journal": old.name, "issn": old_ids[0], "eissn": old_ids[1]})
    with sqlite3.connect(tmp_path / "literature_catalog.sqlite3") as db:
        db.execute("create table papers (doi text primary key, metadata_json text)")
        db.execute("insert into papers values (?,?)", ("10.20517/example", json.dumps({"issn": current_id})))
    page = "https://publisher.test/old"
    covers._write(tmp_path / f"{old.key}.source.json", {"issns": old_ids, "homepage": page})
    covers._write(tmp_path / f"{old.key}.json", {
        "status": "available", "issns": [*old_ids, current_id], "source": page,
        "content_type": "image/png", "sha256": hashlib.sha256(bitmap()).hexdigest(), "checked_at": time.time(),
    })
    (tmp_path / f"{old.key}.image").write_bytes(bitmap())
    item = SimpleNamespace(kind="paper", venue=old.name, extra={"catalog_key": "10.20517/example"})
    modern = covers.identify(item)
    assert modern.issns == (current_id,)
    assert modern.key != old.key
    assert not modern.homepage
    assert not covers.metadata(modern)
    scheduled = []
    monkeypatch.setattr(covers, "_schedule", scheduled.append)
    assert covers.get_or_schedule(item)[0] is None
    assert scheduled == [modern]
    previous = SimpleNamespace(kind="paper", venue=old.name, extra={"eissn": old_ids[1]})
    assert covers.identify(previous).key == old.key
    assert covers.get_or_schedule(previous) == ((bitmap(), "image/png"), False)


def test_homonym_rejected_by_explicit_homepage_journal_identifier():
    from app.services.feed import journal_cover_browser as browser
    paper = covers.Journal("Energy Materials", ("2770-5900",), "")
    with pytest.raises(ValueError, match="identity_unconfirmed"):
        browser.candidates(paper, {
            "title": paper.name, "url": "https://publisher.test/old",
            "html": '<meta name="citation_issn" content="1748-9237"><img alt="Journal cover" src="old.png">',
        })


def test_source_issns_tied_to_cover_take_precedence_over_homonymous_inventory(monkeypatch):
    from nodes.literature.tools import journal_metrics

    inventory_row = covers.Journal("Carbon", ("3079-272X",), "")
    monkeypatch.setattr(inventory, "candidate_index", lru_cache()(lambda: {"carbon": inventory_row}))
    monkeypatch.setattr(journal_metrics, "lookup_journal_metrics", lambda *a, **k: {})
    publisher_ids = ("0008-6223", "1873-3891")
    page = "https://publisher.test/carbon"
    root = covers.cache_dir()
    covers._write(root / f"{inventory_row.key}.source.json", {"homepage": page, "issns": publisher_ids})
    covers._write(root / f"{inventory_row.key}.json", {
        "status": "available", "issns": [*inventory_row.issns, *publisher_ids], "homepage": page,
        "sha256": hashlib.sha256(bitmap()).hexdigest(), "content_type": "image/png", "checked_at": time.time(),
    })
    (root / f"{inventory_row.key}.image").write_bytes(bitmap())
    item = SimpleNamespace(kind="paper", venue="Carbon", extra={"issn": publisher_ids[1]})
    assert covers.identify(item).key == inventory_row.key
    assert covers.get_or_schedule(item) == ((bitmap(), "image/png"), False)
    wrong = SimpleNamespace(kind="paper", venue="Carbon", extra={"issn": inventory_row.issns[0]})
    monkeypatch.setattr(covers, "_schedule", lambda journal: None)
    assert covers.get_or_schedule(wrong)[0] is None


@pytest.fixture
def offlist(monkeypatch):
    from nodes.literature.tools import journal_metrics
    from app.services.feed import journal_cover_bundle
    monkeypatch.setattr(inventory, "candidate_index", lru_cache()(lambda: {}))
    monkeypatch.setattr(journal_metrics, "lookup_journal_metrics", lambda *a, **k: {})
    monkeypatch.setattr(covers, "literature_papers_root", covers.cache_dir)
    monkeypatch.setattr(journal_cover_bundle, "bundle_dir", lambda: covers.cache_dir() / "empty-bundle")


@pytest.mark.asyncio
async def test_recommended_journal_auto_discovered_from_catalog_and_resumes_after_restart(offlist, monkeypatch):
    import json
    import sqlite3
    from collections import OrderedDict, deque

    monkeypatch.setattr(inventory, "_recent", OrderedDict())
    monkeypatch.setattr(inventory, "_snapshots", deque(maxlen=8))
    monkeypatch.setattr(inventory, "_discovery_task", None)
    paper = SimpleNamespace(kind="paper", venue="ACS Applied Energy Materials", extra={"catalog_key": "10.1021/test"})
    default = covers.Journal(paper.venue, ("2574-0962",), "")
    catalog = covers.cache_dir() / "literature_catalog.sqlite3"
    with sqlite3.connect(catalog) as db:
        db.execute("CREATE TABLE papers (doi TEXT PRIMARY KEY, metadata_json TEXT)")
        db.execute("INSERT INTO papers VALUES (?,?)", ("10.1021/test", json.dumps(
            {"pub_type":"article", "metadata_provenance":{"source_type":"journal"}, "issn":"2574-0962"})))
    covers._write(covers.cache_dir() / f"{default.key}.json", {"status":"unavailable","checked_at":time.time(),
                  "lookup_version":covers.LOOKUP_VERSION, "failure_reason":"journal_homepage_unresolved"})
    lookups = []
    async def resolve(journals):
        for journal in journals:
            if not journal.homepage:
                lookups.append(journal.key)
                covers._write(covers.cache_dir() / f"{journal.key}.source.json",
                              {"status":"resolved","issns":journal.issns,"homepage":"https://publisher.test/journal"})
    async def candidates(journal, client):
        return [("https://publisher.test/cover.jpg",journal.homepage)]
    async def download(client, url):
        return bitmap(), {"content_type":"image/png","sha256":hashlib.sha256(bitmap()).hexdigest()}
    monkeypatch.setattr(inventory, "resolve_sources", resolve)
    monkeypatch.setattr(covers, "_candidates", candidates)
    monkeypatch.setattr(covers, "_download", download)
    card = SimpleNamespace(item=paper)
    inventory.observe_recommendations([card,card])
    assert not lookups
    await inventory._discovery_task
    assert covers.get_or_schedule(paper) == ((bitmap(),"image/png"),False)
    inventory._remember.cache_clear()
    [observed] = inventory.inventory_journals()
    assert observed.name == paper.venue and observed.issns == ("2574-0962",)
    # A later inventory pass must reuse the existing cover.
    assert not covers.needs_refresh(observed)
    assert (await inventory.warm_all())["available"] == 1
    assert default.key in lookups


@pytest.mark.parametrize(("venue","kind","source_type"), [
    ("arXiv (Cornell University)", "article", "repository"),
    ("Zenodo", "journal-article", ""),
    ("SSRN Electronic Journal", "article", ""),
    ("Example conference", "proceedings-article", ""),
    ("Symposium", "article", "conference"),
    ("ECS Meeting Abstracts", "journal-article", "journal"),
    ("Journal of Physics: Conference Series", "journal-article", "journal"),
])
def test_serial_or_proceedings_is_not_a_discovered_journal(offlist, venue, kind, source_type):
    paper = SimpleNamespace(kind="paper",venue=venue,extra={"issn":"2574-0962","pub_type":kind,
                            "metadata_provenance":{"source_type":source_type}})
    assert covers.identify(paper, metadata={}) is None
    assert not (covers.cache_dir()/"observed-journals.sqlite3").exists()


def test_concurrent_offlist_homonyms_reserve_distinct_caches_and_deduplicate(offlist):
    from concurrent.futures import ThreadPoolExecutor
    a = covers.Journal("Shared name",("2574-0962",),"",discovered=True)
    b = covers.Journal("Shared name",("2046-2069",),"",discovered=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        x,y,x2,y2 = pool.map(inventory.remember,[a,b,a,b])
    assert x.key != y.key
    assert (x.key,y.key) == (x2.key,y2.key)
    inventory._remember.cache_clear()
    assert {j.key for j in inventory.inventory_journals()} == {x.key,y.key}
    alias = covers.Journal("Shared name (translated)",a.issns,"",discovered=True)
    assert inventory.remember(alias).key == x.key


def test_name_only_metrics_cannot_enroll_an_offlist_journal(offlist, monkeypatch):
    from nodes.literature.tools import journal_metrics
    monkeypatch.setattr(journal_metrics, "lookup_journal_metrics",
                        lambda *a, **kw: {"journal": "Same name", "issn": "2574-0962"})
    assert inventory._journals_for_cards([("", "Same name", {})]) == []
    monkeypatch.setattr(covers, "_schedule", lambda j: pytest.fail("name-only network lookup"))
    assert covers.get_or_schedule(SimpleNamespace(kind="paper", venue="Same name", extra={})) == (None, False)
    assert not (covers.cache_dir() / "observed-journals.sqlite3").exists()


@pytest.mark.asyncio
async def test_private_recommendation_looks_up_missing_configured_journal_but_honors_offline(offlist, monkeypatch):
    journal = covers.Journal("Configured journal", ("2046-2069",), "")
    monkeypatch.setattr(inventory, "candidate_index", lru_cache()(lambda: {covers.journal_key(journal.name):journal}))
    [actual] = inventory._journals_for_cards([("", journal.name, {"issn":"2046-2069"})])
    assert actual.requested and not actual.discovered
    assert not (covers.cache_dir() / "observed-journals.sqlite3").exists()
    entry = {"status":"unavailable","checked_at":time.time(),"lookup_version":covers.LOOKUP_VERSION,
             "failure_reason":"journal_homepage_unresolved"}
    covers._write(covers.cache_dir()/f"{journal.key}.json",entry)
    assert covers.needs_refresh(actual)
    calls = []
    async def resolve(journals):
        calls.extend(j.key for j in journals)
        covers._write(covers.cache_dir()/f"{journal.key}.source.json",
                      {"status":"unresolved","checked_at":time.time()})
    monkeypatch.setattr(inventory, "resolve_sources", resolve)
    await covers.refresh(actual)
    assert calls == [journal.key]
    assert not covers.needs_refresh(actual)
    monkeypatch.setattr(covers.settings, "feed_external_fetch_enabled", False)
    await covers.refresh(actual)
    assert calls == [journal.key]
    monkeypatch.setattr(covers, "_schedule", lambda j: pytest.fail("offline lookup"))
    covers._write(covers.cache_dir()/f"{journal.key}.json",{})
    assert covers.get_or_schedule(SimpleNamespace(kind="paper", venue=journal.name, extra={})) == (None, False)


@pytest.mark.asyncio
async def test_rate_limited_source_retries_after_short_cooldown(offlist, monkeypatch):
    journal = covers.Journal("Requested journal", ("2574-0962",), "", discovered=True, requested=True)
    monkeypatch.setattr(inventory, "_source_retry_at", 0)
    requests = []
    client_type = httpx.AsyncClient
    def client(**kwargs):
        def respond(request):
            requests.append(request)
            return httpx.Response(429)
        return client_type(transport=httpx.MockTransport(respond), **kwargs)
    monkeypatch.setattr(httpx, "AsyncClient", client)
    await covers.refresh(journal)
    entry = covers.metadata(journal)
    assert len(requests) == 1 and requests[0].url.host == "api.openalex.org"
    assert 0 < entry["retry_at"] - time.time() <= 300
    assert not covers.needs_refresh(journal)
    monkeypatch.setattr(time,"time", lambda: entry["retry_at"] + 1)
    assert covers.needs_refresh(journal)


@pytest.mark.asyncio
async def test_recommendation_snapshot_continues_beyond_first_batch_without_another_page(offlist, monkeypatch):
    from collections import OrderedDict, deque

    seen = []
    def classify(batch):
        seen.extend(key for key, venue, extra in batch)
        return []
    monkeypatch.setattr(inventory,"_journals_for_cards",classify)
    monkeypatch.setattr(inventory,"_BATCH",2)
    monkeypatch.setattr(inventory,"_recent",OrderedDict())
    monkeypatch.setattr(inventory,"_snapshots",deque(maxlen=8))
    monkeypatch.setattr(inventory,"_discovery_task",None)
    cards = [SimpleNamespace(item=SimpleNamespace(kind="paper",venue="Journal One",extra={"doi":str(i)}))
             for i in range(7)]
    inventory.observe_recommendations(cards)
    await inventory._discovery_task
    assert seen == [str(i) for i in range(7)]
    inventory.observe_recommendations(cards)
    await inventory._discovery_task
    assert len(seen) == 7


def _hold_first_registry_write(path, acquired, release):
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(path)) as db:
        db.execute("BEGIN IMMEDIATE")
        acquired.set()
        release.wait(30)


def test_busy_new_registry_defers_card_and_preserves_homonyms_across_processes(offlist):
    import multiprocessing
    from concurrent.futures import ThreadPoolExecutor, TimeoutError

    root = covers.cache_dir()
    first = covers.Journal("Shared name", ("2574-0962",), "", discovered=True, requested=True)
    other = covers.Journal(first.name, ("2046-2069",), "", discovered=True, requested=True)
    item = SimpleNamespace(kind="paper", venue=other.name, extra={"issn": other.issns[0]})
    # An old cover keyed only by name has no proof of which edition it belongs to.
    legacy = bitmap()
    (root / f"{first.key}.image").write_bytes(legacy)
    covers._write(root / f"{first.key}.json", {
        "status": "available", "checked_at": time.time(), "lookup_version": covers.LOOKUP_VERSION,
        "content_type": "image/png", "sha256": hashlib.sha256(legacy).hexdigest(),
    })
    ctx = multiprocessing.get_context("spawn")
    acquired, release = ctx.Event(), ctx.Event()
    holder = ctx.Process(target=_hold_first_registry_write,
                         args=(root / "observed-journals.sqlite3", acquired, release))
    holder.start()
    try:
        assert acquired.wait(20)
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = pool.submit(inventory.remember, first)
            try:
                assert inventory.inventory_journals() == []
                # A card may return its layout fallback while a worker is still writing.
                assert pool.submit(covers.get_or_schedule, item).result(timeout=1) == (None, True)
                with pytest.raises(TimeoutError):
                    pending.result(timeout=0.25)
            finally:
                release.set()
            assert pending.result(timeout=10).key == first.key
    finally:
        release.set()
        holder.join(30)
    assert holder.exitcode == 0
    reserved = inventory.remember(other)
    assert reserved.key != first.key
    correct = bitmap((160, 220))
    covers.save_cover(reserved, (correct, {
        "content_type": "image/png", "sha256": hashlib.sha256(correct).hexdigest(),
    }), "https://publisher.test/other-journal", method="publisher")
    assert covers.get_or_schedule(item) == ((correct, "image/png"), False)
