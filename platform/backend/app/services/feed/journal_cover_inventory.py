"""Inventory and resumable cover lookup for every configured candidate journal."""
from __future__ import annotations

import asyncio
from collections import Counter, OrderedDict, deque
from contextlib import closing
import csv
from dataclasses import replace
from functools import lru_cache
from itertools import islice
import io
import json
import logging
import os
from pathlib import Path
import sqlite3
import time
import tempfile
from types import SimpleNamespace

import httpx

from app.config import settings
from app.services.feed import journal_covers as covers

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[5]
SOURCE_TTL = 90 * 86400
_BATCH = 64
_recent: OrderedDict = OrderedDict()
_snapshots = deque(maxlen=8)
_discovery_task: asyncio.Task | None = None
_resolving: dict[str, asyncio.Future] = {}
_source_retry_at = 0.0


def _rows(filename: str, env: str = "") -> list[dict]:
    path = Path(os.environ.get(env) or ROOT / "docs" / filename)
    try:
        with path.open(encoding="utf-8", newline="") as stream:
            return list(csv.DictReader(stream, delimiter="\t"))
    except OSError:
        return []


@lru_cache(maxsize=1)
def candidate_index() -> dict[str, covers.Journal]:
    """Union of CAS Q1/Q2, mapped and generic pools; covers do not change admission."""
    result: dict[str, covers.Journal] = {}
    publishers = {covers.journal_key(r["journal_name"]): r for r in _rows("xiaohongshu_journal_issn.tsv")}
    from nodes.literature.tools.journal_metrics import lookup_journal_metrics
    for row in (
        _rows("cas_q1_q2_journals.tsv", "HARNESS_CAS_Q1_Q2_JOURNALS")
        + _rows("xiaohongshu_journal_map.tsv", "HARNESS_JOURNAL_DOMAIN_MAP")
        + _rows("xiaohongshu_generic_journal_pool.tsv")
    ):
        name = row.get("journal_name", "").strip()
        if not name:
            continue
        key = covers.journal_key(name)
        prior = result.get(key)
        extra = publishers.get(key, {})
        metrics = lookup_journal_metrics(name)
        issns = covers._issns(*(prior.issns if prior else ()), row.get("issn"), extra.get("issn"))
        metric_issns = covers._registered_issns(covers._issns(metrics.get("issn"), metrics.get("eissn")))
        if not covers.issns_conflict(issns, metric_issns):
            issns = covers._issns(*issns, *metric_issns)
        journal = covers.Journal(
            prior.name if prior else name, issns,
            (prior.publisher if prior else "") or row.get("publisher") or extra.get("publisher") or "",
        )
        result[key] = journal
    return result


@lru_cache(maxsize=4096)
def _remember(root: Path, journal: covers.Journal, timeout: float) -> covers.Journal:
    # Separate processes can see different papers from two homonymous journals
    # at the same time. Reserve their cache keys in one short local transaction.
    with closing(sqlite3.connect(root / "observed-journals.sqlite3", timeout=timeout)) as db, db:
        # The first writer initializes the schema and reserves its journal
        # atomically. Other workers wait once, including on a brand-new file.
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS journals (name_key TEXT NOT NULL, cache_key TEXT PRIMARY KEY, "
                   "name TEXT NOT NULL, issns TEXT NOT NULL, publisher TEXT NOT NULL, edition TEXT NOT NULL)")
        db.execute("CREATE INDEX IF NOT EXISTS journals_name ON journals(name_key)")
        db.execute("CREATE TABLE IF NOT EXISTS serials (issn TEXT PRIMARY KEY, cache_key TEXT NOT NULL)")
        name_key = covers.journal_key(journal.name)
        existing = db.execute(
            "SELECT name,issns,edition FROM journals WHERE cache_key IN "
            "(SELECT cache_key FROM serials WHERE issn IN (SELECT value FROM json_each(?))) "
            "ORDER BY name_key=? DESC, cache_key LIMIT 1", (json.dumps(journal.issns), name_key)).fetchone()
        if existing:
            name, ids, edition = existing
            journal = replace(journal, name=name, issns=covers._issns(ids, journal.issns), edition_issn=edition)
            db.execute("UPDATE journals SET issns=? WHERE cache_key=?", (json.dumps(journal.issns), journal.key))
        else:
            base_reserved = db.execute("SELECT 1 FROM journals WHERE cache_key=?", (journal.key,)).fetchone()
            if base_reserved and not journal.edition_issn:
                journal = replace(journal, edition_issn=min(journal.issns))
            db.execute("INSERT INTO journals VALUES (?,?,?,?,?,?)",
                       (name_key, journal.key, journal.name, json.dumps(journal.issns), journal.publisher, journal.edition_issn))
        db.executemany("INSERT OR IGNORE INTO serials VALUES (?,?)", ((issn, journal.key) for issn in journal.issns))
    return journal


def remember(journal: covers.Journal, *, timeout: float = 5.0) -> covers.Journal:
    # Homepage URLs come from the verified source cache; store only public
    # journal identity, never the paper, account, project or subscription.
    registry = _remember(covers.cache_dir(), replace(journal, homepage=""), timeout)
    return replace(journal, name=registry.name, issns=registry.issns, edition_issn=registry.edition_issn)


def inventory_journals() -> list[covers.Journal]:
    journals = {j.key: j for j in candidate_index().values()}
    registry = covers.cache_dir() / "observed-journals.sqlite3"
    if registry.is_file():
        with closing(sqlite3.connect(registry.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='journals'").fetchone():
                for name, ids, publisher, edition in db.execute("SELECT name,issns,publisher,edition FROM journals"):
                    journal = covers.Journal(name, covers._issns(ids), publisher, edition_issn=edition, discovered=True)
                    journals.setdefault(journal.key, journal)
    return list(journals.values())


def _journals_for_cards(batch: list) -> list[covers.Journal]:
    catalog = covers.literature_papers_root() / "literature_catalog.sqlite3"
    keys = [key for key, _, _ in batch if key]
    metadata = {}
    if keys and catalog.is_file():
        with closing(sqlite3.connect(catalog.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            for key, raw in db.execute("SELECT doi, metadata_json FROM papers "
                                       "WHERE doi IN (SELECT value FROM json_each(?))", (json.dumps(keys),)):
                try:
                    entry = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if isinstance(entry, dict):
                    metadata[key] = entry
    journals = {}
    for key, venue, extra in batch:
        item = SimpleNamespace(kind="paper", venue=venue, extra=extra)
        journal = covers.identify(item, metadata=metadata.get(key) or {})
        if journal and journal.requested:
            if journal.discovered:
                journal = remember(journal)
            journals[journal.key] = journal
    return list(journals.values())


async def _discover_recommended() -> None:
    while _snapshots:
        cards = list(islice(_snapshots[0], _BATCH))
        if not cards:
            _snapshots.popleft()
            continue
        pending = _new_cards(cards)
        if not pending:
            await asyncio.sleep(0)
            continue
        try:
            journals = await asyncio.to_thread(_journals_for_cards, list(pending.values()))
            due = []
            for journal in journals:
                entry = covers.metadata(journal)
                if entry.get("status") != "available" and covers._cover_lookup_due(journal, entry):
                    due.append(journal)
            if due:
                await resolve_sources([j for j in due if not j.homepage])
                await asyncio.gather(*(covers.ensure(enriched(j)) for j in due))
            retry_times = [e.get("retry_at") for j in due if (e := covers.metadata(j)).get("status") != "available"]
            if retry_at := min((t for t in retry_times if t), default=0):
                for key in pending:
                    _recent[key] = time.monotonic() + max(1, retry_at - time.time())
        except (OSError, ValueError, sqlite3.Error):
            logger.exception("Could not register journals from recommendation cards")
            for key in pending:
                _recent[key] = time.monotonic() + 60


def _new_cards(cards) -> dict:
    now = time.monotonic()
    pending = {}
    for card in cards:
        item = card.item
        venue = item.venue or ""
        if item.kind != "paper" or not venue or covers._NOT_A_JOURNAL_VENUE.search(venue):
            continue
        raw = item.extra or {}
        key = str(raw.get("catalog_key") or raw.get("doi") or "")
        ids = covers._issns(raw.get("issn"), raw.get("eissn"))
        seen_key = (key, venue, ids, str(raw.get("pub_type") or ""))
        if _recent.get(seen_key, 0) > now:
            continue
        extra = {k: raw[k] for k in ("doi", "issn", "eissn", "pub_type", "metadata_provenance") if k in raw}
        pending[seen_key] = key, venue, extra
        _recent[seen_key] = now + covers.NEGATIVE_TTL
        _recent.move_to_end(seen_key)
        if len(_recent) > 32768:
            _recent.popitem(last=False)
    return pending


def observe_recommendations(cards) -> None:
    """Scan each admitted pool to its end, in batches behind card delivery."""
    global _discovery_task
    if not cards or not settings.feed_external_fetch_enabled or not settings.feed_collector_enabled:
        return
    if len(_snapshots) < _snapshots.maxlen:
        # Reference the existing cached pool until consumed. Never copy the
        # entire pool. Later rebuilds offer it again if concurrent pools filled the queue.
        _snapshots.append(iter(cards))
    if _discovery_task is None or _discovery_task.done():
        _discovery_task = asyncio.create_task(_discover_recommended(), name="feed-recommended-journal-covers")


def enriched(journal: covers.Journal, source: dict | None = None) -> covers.Journal:
    if source is None:
        source = covers._read(covers.cache_dir() / f"{journal.key}.source.json")
    source_issns = covers._issns(source.get("issns"))
    if covers.issns_conflict(journal.issns, source_issns):
        return journal
    return replace(
        journal,
        issns=source_issns or journal.issns,
        publisher=source.get("publisher") or journal.publisher,
        homepage=source.get("browser_homepage") or source.get("homepage") or journal.homepage,
    )


def _source_entry(journal: covers.Journal, results: list[dict], *, by_name: bool = False) -> dict:
    matches = [
        r for r in results
        if (covers.journal_key(r.get("display_name", "")) == covers.journal_key(journal.name)
            and not covers.issns_conflict(journal.issns, covers._issns(r.get("issn")))
            if by_name else bool(set(covers._issns(r.get("issn"))) & set(journal.issns)))
    ]
    matches.sort(key=lambda r: covers.journal_key(r.get("display_name", "")) != covers.journal_key(journal.name))
    entry = {"checked_at": time.time(), "status": "unresolved"}
    if matches:
        match = matches[0]
        if by_name and any(covers.issns_conflict(covers._issns(match.get("issn")), covers._issns(r.get("issn")))
                           for r in matches[1:]):
            return entry
        entry.update(
            status="resolved", source_id=match.get("id"),
            source_name=match.get("display_name"), issns=match.get("issn") or [],
            publisher=match.get("host_organization_name") or "",
            homepage=match.get("homepage_url") or "",
            match_method="exact_name" if by_name else "issn",
        )
    return entry


async def resolve_sources(journals: list[covers.Journal]) -> None:
    """ISSN batches avoid thousands of individual metadata searches."""
    if not journals or not settings.feed_external_fetch_enabled or time.monotonic() < _source_retry_at:
        return
    root = covers.cache_dir()
    due = []
    for journal in journals:
        entry = covers._read(root / f"{journal.key}.source.json")
        ttl = SOURCE_TTL if entry.get("status") == "resolved" else covers.NEGATIVE_TTL
        if time.time() - float(entry.get("checked_at", 0)) >= ttl:
            due.append(journal)
    if not due:
        return
    groups = []
    with_issn = [j for j in due if j.issns]
    for start in range(0, len(with_issn), 20):
        groups.append((with_issn[start:start + 20], False))
    groups.extend(([j], True) for j in due if not j.issns)
    queue = iter(groups)
    paused = asyncio.Event()
    async with httpx.AsyncClient(timeout=15) as client:
        async def worker():
            global _source_retry_at
            for batch, by_name in queue:
                if paused.is_set() or time.monotonic() < _source_retry_at:
                    return
                # The batch inventory and a just-opened card can need the same source.
                waits = [_resolving[j.key] for j in batch if j.key in _resolving]
                batch = [j for j in batch if j.key not in _resolving]
                if not batch:
                    await asyncio.gather(*(asyncio.shield(future) for future in waits))
                    continue
                finished = asyncio.get_running_loop().create_future()
                for journal in batch:
                    _resolving[journal.key] = finished
                params = {
                    "per-page": "50",
                    "select": "id,type,display_name,issn,homepage_url,host_organization_name",
                }
                if by_name:
                    params["search"] = batch[0].name
                else:
                    identifiers = list(dict.fromkeys(i for j in batch for i in j.issns[:2]))
                    params["filter"] = "issn:" + "|".join(identifiers)
                try:
                    response = await client.get("https://api.openalex.org/sources", params=params)
                    if response.status_code in (401, 403, 429):
                        paused.set()
                        _source_retry_at = time.monotonic() + 300
                        logger.info("Journal homepage discovery paused: HTTP %s", response.status_code)
                        return
                    response.raise_for_status()
                    results = response.json().get("results", [])
                    for journal in batch:
                        candidates = [r for r in results if r.get("type") == "journal"] if journal.discovered else results
                        covers._write(root / f"{journal.key}.source.json",
                                      _source_entry(journal, candidates, by_name=by_name))
                except (httpx.HTTPError, ValueError):
                    # Leave unresolved records due; a transient error is not a negative result.
                    pass
                finally:
                    for journal in batch:
                        _resolving.pop(journal.key, None)
                    finished.set_result(None)
                if waits:
                    await asyncio.gather(*(asyncio.shield(future) for future in waits))
                await asyncio.sleep(0.25)
        await asyncio.gather(*(worker() for _ in range(3)))


def write_report(journals: list[covers.Journal], *, running: bool) -> dict:
    root = covers.cache_dir()
    counts: Counter = Counter()
    output = io.StringIO()
    writer = csv.writer(output, delimiter="\t")
    writer.writerow(["journal", "issns", "publisher", "homepage", "status", "reason", "cover_url", "checked_at"])
    for original in journals:
        journal = enriched(original)
        entry = covers.metadata(journal)
        status = entry.get("status", "pending")
        counts[status] += 1
        writer.writerow([
            journal.name, ";".join(journal.issns), journal.publisher, journal.homepage,
            status, entry.get("failure_reason", ""), entry.get("image_url", ""),
            entry.get("checked_at", ""),
        ])
    report = {"total": len(journals), **counts, "running": running, "updated_at": time.time()}
    covers._write(root / "coverage.json", report)
    target = root / "coverage.tsv"
    with tempfile.NamedTemporaryFile(mode="w", dir=root, delete=False, encoding="utf-8") as handle:
        handle.write(output.getvalue())
    Path(handle.name).replace(target)
    return report


async def warm_all() -> dict:
    journals = await asyncio.to_thread(inventory_journals)
    await asyncio.to_thread(write_report, journals, running=True)
    await resolve_sources(journals)
    pending = [enriched(j) for j in journals]
    queue = iter(j for j in pending if covers.needs_refresh(j))
    completed = 0
    report_lock = asyncio.Lock()

    async def worker():
        nonlocal completed
        for original in queue:
            journal = enriched(original)
            if covers.needs_refresh(journal):
                try:
                    await covers.ensure(journal)
                except Exception:
                    logger.exception("Journal cover lookup failed for %s", journal.name)
            completed += 1
            if completed % 100 == 0:
                # Disk scans must not block API requests on the event loop.
                async with report_lock:
                    report = await asyncio.to_thread(write_report, journals, running=True)
                logger.info("Journal covers: %s", report)
    await asyncio.gather(*(worker() for _ in range(6)))
    return await asyncio.to_thread(write_report, journals, running=False)


async def run_forever() -> None:
    while True:
        try:
            await warm_all()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Journal cover inventory round failed")
        await asyncio.sleep(3600)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    # HTTP URLs can contain provider parameters; only our aggregate log is needed.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    print(asyncio.run(warm_all()), flush=True)
