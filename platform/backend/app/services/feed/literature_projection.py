"""Project the shared literature catalog into the feed read model.

The per-paper ``index.json`` files and their SQLite catalog remain the paper
fact source.  ``feed_items`` only carries the small, rebuildable projection the
feed needs for stable identities, visibility and engagement foreign keys.
"""

from __future__ import annotations

from app.services.harness_imports import harness_module

from app.services.feed.profile import journal_display_name

import hashlib
import html
import json
import os
import re
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.feed import FeedItem, FeedItemKind, FeedVisibility
from app.schemas.feed import FeedItemOut
from app.services.feed import windows
from app.services.feed.paper_abstract import clean_abstract_text, paper_abstract, paper_text


def abstract_processing_status(metadata: dict) -> str:
    return harness_module("shared.contrib.literature_status").abstract_processing_status(metadata)


def literature_papers_root() -> Path:
    """Return the same shared paper root used by the literature node.

    The platform used to derive this path from ``PLATFORM_DATA_ROOT`` while the
    literature node derives it from ``core.paths``. That split made harvesting
    succeed while every projection round saw another (usually empty) catalog.
    """
    configured = os.environ.get("HARNESS_LITERATURE_HOME", "").strip()
    if configured:
        literature_home = Path(configured).expanduser()
        return literature_home.resolve() / "papers"

    harness_paths = harness_module("core.paths")
    return harness_paths.literature_papers_dir().resolve()


def preparation_status(metadata: dict) -> str:
    """Recognize completed legacy lookups even when no abstract was available."""
    if abstract_processing_status(metadata) in {"retry_pending", "access_blocked"}:
        return "pending"
    if metadata.get("literature_preparation"):
        return str(metadata["literature_preparation"])
    image = metadata.get("image") if isinstance(metadata.get("image"), dict) else {}
    metadata_done = bool(str(metadata.get("abstract") or "").strip()) or metadata.get("abstract_lookup_completed") is True
    figure_done = image.get("status") in {"available", "generated"}
    return "ready" if metadata_done and figure_done else "pending"


def publication_datetime(raw: object, year: object = None) -> datetime | None:
    """Parse source dates without treating the harvest time as publication time.

    Crossref commonly emits unpadded values such as ``2026-8-5``.  Month/year
    precision is kept conservative by using the first day of that period.
    """
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=UTC)
    text = " ".join(str(raw or "").strip().split())
    if text:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        except ValueError:
            pass
        date_part = text.split("T", 1)[0].replace("/", "-").replace(".", "-")
        parts = date_part.split("-")
        try:
            if len(parts) >= 3 and all(part.isdigit() for part in parts[:3]):
                return datetime(int(parts[0]), int(parts[1]), int(parts[2]), tzinfo=UTC)
            if len(parts) >= 2 and all(part.isdigit() for part in parts[:2]):
                return datetime(int(parts[0]), int(parts[1]), 1, tzinfo=UTC)
            if len(parts) == 1 and parts[0].isdigit():
                return datetime(int(parts[0]), 1, 1, tzinfo=UTC)
        except ValueError:
            pass
    try:
        return datetime(int(year), 1, 1, tzinfo=UTC)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True, slots=True)
class ProjectionReport:
    seen: int = 0
    stored: int = 0
    duplicates: int = 0
    rejected: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "seen": self.seen,
            "stored": self.stored,
            "duplicates": self.duplicates,
            "rejected": self.rejected,
        }


def _metadata(raw: object) -> dict:
    try:
        parsed = json.loads(str(raw or "{}"))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _canonical_key(catalog_key: str, metadata: dict) -> str:
    rss_key = str(metadata.get("rss_canonical_key") or "").strip()
    if rss_key:
        return rss_key
    normalized = catalog_key.strip().lower()
    return normalized if normalized.startswith("url:") else f"doi:{normalized}"


def _plain_text(value: object) -> str:
    """Remove JATS/HTML wrappers and normalize source line wrapping."""
    without_tags = re.sub(r"<[^>]+>", " ", str(value or ""))
    return " ".join(html.unescape(without_tags).split())


_LEGACY_PREVIEW = 1200
_POSSIBLE_SCRIPT = re.compile(r"(?:^| )[(0-9x+−][0-9x+.−‐\-–/()]{0,12}(?= |$|[):,])")


def prepare_paper_text(items: list[FeedItemOut]) -> None:
    """Prepare the source text on a detached card list before caching or translating."""
    papers = [item for item in items if item.kind == FeedItemKind.PAPER
              and not item.extra.get("cnki_local")]
    restore_catalog_text(papers, literature_papers_root() / "literature_catalog.sqlite3")
    for item in papers:
        if not item.summary:
            continue
        summary = clean_abstract_text(item.summary)
        if summary != item.summary:
            item.summary = summary or None
            item.abstract_zh = None


def restore_catalog_text(items: list[FeedItemOut], catalog: Path) -> None:
    """Recover previews and flattened titles on response objects before translation.

    Older cards may never be projected again. Read just their keys from the
    original archive, not the search index (which can itself contain a preview).
    """
    pending: dict[str, list[FeedItemOut]] = {}
    for item in items:
        if item.kind != FeedItemKind.PAPER:
            continue
        if len(item.summary or "") != _LEGACY_PREVIEW and not _POSSIBLE_SCRIPT.search(item.title):
            continue
        key = item.extra.get("catalog_key")
        if (not isinstance(key, str) or item.extra.get("literature_catalog") is not True
                or item.extra.get("cnki_local")):
            continue
        if key.startswith("url:"):
            if (item.extra.get("doi") or not item.url
                    or key != "url:" + hashlib.sha256(item.url.encode()).hexdigest()[:32]):
                continue
        elif item.extra.get("doi") != key or not re.match(r"^(?:https?://(?:dx\.)?doi\.org/)?10\.\d+/.+", key):
            continue
        pending.setdefault(key, []).append(item)
    if not pending or not catalog.is_file():
        return
    from app.services.feed.ingest import extra_with_witness, neutralise_author_written
    from app.services.harness_imports import ensure_harness_importable

    ensure_harness_importable()
    try:
        with closing(sqlite3.connect(catalog.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as conn:
            rows = conn.execute(
                """SELECT doi, json_extract(metadata_json, '$.abstract'),
                          json_extract(metadata_json, '$.url'), json_extract(metadata_json, '$.title')
                   FROM papers
                   WHERE doi IN (SELECT value FROM json_each(?)) AND json_valid(metadata_json)""",
                (json.dumps(list(pending)),),
            )
            for key, raw, url, title in rows:
                legacy = _plain_text(raw) if isinstance(raw, str) and len(raw) > _LEGACY_PREVIEW else ""
                old_title = _plain_text(title)[:2000] if isinstance(title, str) else ""
                for item in pending[key]:
                    if key.startswith("url:") and (item.url != url or item.title != old_title):
                        continue
                    replacements = {}
                    if old_title and old_title == item.title and re.search(r"<(?:jats:)?(?:sub|sup)>", title, re.I):
                        formatted = paper_text(title)[:2000]
                        if formatted and formatted != item.title:
                            replacements["title"] = formatted
                    if len(legacy) > _LEGACY_PREVIEW and item.summary == legacy[:_LEGACY_PREVIEW]:
                        full = paper_abstract(raw)
                        if full and full != item.summary:
                            replacements["summary"] = full
                    if not replacements:
                        continue
                    clean, witness = neutralise_author_written(
                        replacements, via="feed.literature_projection",
                    )
                    if "title" in clean:
                        item.title = clean["title"]
                        item.title_zh = None
                    if "summary" in clean:
                        item.summary = clean["summary"]
                        item.abstract_zh = None
                    item.extra = extra_with_witness(item.extra, witness)
    except sqlite3.Error:
        # An old, missing or busy archive must not break the rest of the feed.
        return


def _only_lost_characters(previous: str, incoming: str) -> bool:
    """Reject a damaged copy only if every other character still matches."""
    if "\ufffd" not in incoming or "\ufffd" in previous:
        return False
    pos = 0
    for char in previous:
        # A publisher can replace each half of one UTF-16 pair (e.g. 𝜇) separately.
        if ord(char) > 0xFFFF and incoming.startswith("\ufffd\ufffd", pos):
            pos += 2
        elif incoming.startswith((char, "\ufffd"), pos):
            pos += 1
        else:
            return False
    return pos == len(incoming)


def _refresh(item: FeedItem, values: dict, *, filtered_abstract: bool) -> None:
    from app.services.feed.ingest import extra_with_witness
    from shared.lib.external_content import WITNESS_FIELD

    previous, incoming = item.summary or "", values["summary"] or ""
    # Accept revisions (even shorter ones), but not a known preview, a formula
    # cut off at the comparison sign, or a notice replacing a valid abstract.
    if previous and values["kind"] == item.kind == FeedItemKind.PAPER:
        preview = len(previous) > _LEGACY_PREVIEW and incoming == previous[:_LEGACY_PREVIEW].rstrip()
        unfinished = (incoming.count("$$") % 2 and previous.startswith(incoming + "<")
                      and previous.count("$$") % 2 == 0)
        if (preview or unfinished or _only_lost_characters(previous, incoming)
                or (filtered_abstract and clean_abstract_text(previous))):
            values = {**values, "summary": previous}
    for field, value in values.items():
        if field == "extra":
            value = extra_with_witness(value, (item.extra or {}).get(WITNESS_FIELD))
        setattr(item, field, value)


def _authors(value: object) -> list[str]:
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if not isinstance(value, list):
        return []
    result = []
    for author in value:
        if isinstance(author, dict):
            name = f"{author.get('given', '')} {author.get('family', '')}".strip()
        else:
            name = str(author).strip()
        if name:
            result.append(name)
    return result


async def project_literature_catalog(
    db: AsyncSession, *, limit: int = 50, profile_user_id: str | None = None,
    catalog_keys: list[str] | None = None
) -> ProjectionReport:
    """Refresh a bounded batch of feed rows from the shared catalog."""
    if catalog_keys is not None and not catalog_keys:
        return ProjectionReport()
    catalog = literature_papers_root() / "literature_catalog.sqlite3"
    if not catalog.is_file():
        return ProjectionReport()
    try:
        with sqlite3.connect(catalog, timeout=5) as conn:
            owner_clause = ""
            params: tuple[object, ...] = ()
            if profile_user_id:
                owner_clause = """WHERE json_valid(metadata_json)
                    AND EXISTS (SELECT 1 FROM json_each(metadata_json, '$.profile_user_ids')
                                WHERE value = ?)"""
                params = (str(profile_user_id),)
            if catalog_keys is not None:
                owner_clause += (" AND " if owner_clause else "WHERE ") + "doi IN (SELECT value FROM json_each(?))"
                params += (json.dumps(catalog_keys),)
            rows = conn.execute(
                f"""SELECT doi,title,source,year,article_dir,metadata_json,
                          published_at,updated_at
                     FROM papers {owner_clause} ORDER BY updated_at DESC LIMIT ?""",
                (*params, max(1, int(limit))),
            ).fetchall()
    except sqlite3.Error:
        return ProjectionReport()
    if not rows:
        return ProjectionReport()

    from nodes.literature.tools.journal_policy import JournalDecision, decide
    from nodes.literature.tools.journal_scope import current_domains

    from app.services.feed.ingest import extra_with_witness, neutralise_author_written

    prepared: list[tuple] = []
    for row in rows:
        catalog_key, title, source, year, article_dir, raw, published_at, updated_at = row
        metadata = _metadata(raw)
        canonical_key = _canonical_key(str(catalog_key or ""), metadata)
        if not canonical_key or not str(title or "").strip():
            continue
        routes = {
            str(route) for route in (metadata.get("feed_acquisition_routes") or [])
            if str(route)
        }
        routed_domains = tuple(dict.fromkeys(
            str(code) for code in (metadata.get("second_level_domains") or [])
            if str(code)
        ))
        if "journal" in routes and metadata.get("journal_harvest_verified") is True:
            routed_domains = current_domains(
                str(metadata.get("venue") or ""), routed_domains,
                str(title or ""), str(metadata.get("abstract") or ""),
            )
        # 课题路线（project_profile / web）**和用户直接订阅的路线**（scholar，
        # 以及明确标了 subscription_requested 的期刊订阅）都不走期刊映射判定：
        # 它们由用户点名的检索请求产生，靠 profile_user_ids + 检索相关度准入，
        # 不属于「按离线期刊映射表扫出来的本领域动态」，也不该被
        # journal_policy.decide 以「不是期刊文章」拒掉。
        #
        # scholar 路线此前落进下面的 else 分支，于是「订阅了学者」采集回来的东西
        # 全部被投影丢弃 —— 症状是订阅学者永远没有内容，而采集日志显示"archived
        # N item(s)"（2026-09-21 实测：库里有 7 条 route=scholar，feed_items 里 0 条）。
        #
        # journal 路线的例外条件仍然成立：只有喂了 journal_harvest_verified 的
        # 期刊映射产物才免检，普通 journal 记录照旧过 decide。
        if (
            "project_profile" in routes
            or "web" in routes
            or "scholar" in routes
            or metadata.get("subscription_requested") is True
            or ("journal" in routes and metadata.get("journal_harvest_verified") is True)
        ):
            decision = JournalDecision(
                True,
                str(metadata.get("classification_mode") or "feed_acquisition_route"),
                routed_domains,
            )
        else:
            decision = decide(
                venue=journal_display_name(metadata.get("venue")),
                source=str(metadata.get("source") or source or ""),
                pub_type=str(metadata.get("pub_type") or ""),
                title=str(title or ""),
                abstract=str(metadata.get("abstract") or ""),
            )
        prepared.append(
            (
                row,
                metadata,
                canonical_key,
                decision,
                publication_datetime(
                    published_at
                    or metadata.get("pub_date")
                    or metadata.get("publication_date")
                    or metadata.get("published_at"),
                    year,
                ),
            )
        )

    keys = [entry[2] for entry in prepared]
    existing = {}
    if keys:
        existing = {
            item.canonical_key: item
            for item in (await db.execute(select(FeedItem).where(FeedItem.canonical_key.in_(keys))))
            .scalars()
            .all()
        }

    stored = duplicates = rejected = 0
    for entry in prepared:
        row, metadata, canonical_key, decision, published = entry
        catalog_key, title, _source, _year, article_dir, _raw, _published, updated_at = row
        item = existing.get(canonical_key)
        if not decision.accepted:
            rejected += 1
            if item is not None and item.kind == FeedItemKind.PAPER:
                item.extra = {
                    **(item.extra or {}),
                    "literature_catalog": True,
                    "literature_eligible": False,
                    "catalog_key": str(catalog_key).lower(),
                }
            continue

        # The policy decision, not stale metadata copied into the catalog, owns
        # the delivery address.  This is what makes a corrected mapping take
        # effect on the next projection round.
        domains = list(dict.fromkeys(str(value) for value in decision.domains if value))
        real_doi = "" if str(catalog_key).startswith("url:") else str(catalog_key).lower()
        url = str(metadata.get("url") or "").strip()
        if not url and real_doi:
            url = f"https://doi.org/{real_doi}"
        extra = {
            **(item.extra if item is not None and isinstance(item.extra, dict) else {}),
            "literature_catalog": True,
            "literature_eligible": True,
            "doi": real_doi,
            "catalog_key": str(catalog_key).lower(),
            "article_dir": str(article_dir or ""),
            "classification_mode": decision.reason,
            "journal_harvest_verified": metadata.get("journal_harvest_verified") is True,
            "feed_acquisition_routes": sorted(
                str(route) for route in (metadata.get("feed_acquisition_routes") or [])
                if str(route)
            ),
            "profile_user_ids": list(metadata.get("profile_user_ids") or []),
            "cas_quartile": metadata.get("cas_quartile"),
            "jcr_quartile": metadata.get("jcr_quartile"),
            "citations": int(metadata.get("citations") or 0),
            "source": str(metadata.get("source") or _source or ""),
            "discovery_query": str(metadata.get("discovery_query") or ""),
            "profile_query_relevance": metadata.get("profile_query_relevance"),
            "web_search_backend": str(metadata.get("web_search_backend") or ""),
            "web_authority": metadata.get("web_authority"),
            "web_traceability": metadata.get("web_traceability"),
            "discovered_at": str(metadata.get("discovered_at") or ""),
            # 保留来源真实日期精度。YYYY-MM 在目录中表示“本月发表、日未知”，
            # 不能在投影后被误当成当月 1 日并被七天候选窗口提前淘汰。
            "publication_date_precision": (
                "day"
                if windows.publication_precision(
                    metadata.get("pub_date") or metadata.get("publication_date")
                ) == "day" and published is not None and published.day != 1
                else str(
                    metadata.get("publication_date_precision")
                    or windows.publication_precision(
                        metadata.get("pub_date") or metadata.get("publication_date")
                    )
                )
            ),
            "publication_date_unverified": bool(metadata.get("publication_date_unverified")),
            "author_identities": metadata.get("author_identities") or [],
            "verified_author_ids": metadata.get("verified_author_ids") or [],
            "literature_preparation": preparation_status(metadata),
            "abstract_status": abstract_processing_status(metadata),
            "abstract_lookup_retry_after": metadata.get("abstract_lookup_retry_after"),
            "abstract_enrichment_attempted": bool(metadata.get("abstract_enrichment_attempted")),
            "abstract_lookup_completed": bool(metadata.get("abstract_lookup_completed") or (metadata.get("abstract_enrichment_attempted") and metadata.get("literature_preparation") == "ready")),
        }
        # web 路线是「资讯/新闻」通道，不是论文：网页发现的新闻、博客、行业
        # 动态不该套「论文」徽章。project_profile / journal 才是 paper 形态。
        routes = {
            str(route) for route in (metadata.get("feed_acquisition_routes") or [])
            if str(route)
        }
        kind = FeedItemKind.NEWS if "web" in routes else FeedItemKind.PAPER
        values = {
            "kind": kind,
            "title": (paper_text(title) if kind == FeedItemKind.PAPER else _plain_text(title))[:2000],
            "url": url or None,
            "summary": (
                paper_abstract(metadata.get("abstract"))
                if kind == FeedItemKind.PAPER else _plain_text(metadata.get("abstract"))[:1200]
            ) or None,
            "authors": _authors(metadata.get("zenodo_creators") or metadata.get("authors"))[:50],
            "venue": str(metadata.get("venue") or "")[:200] or None,
            "published_at": published,
            "domains": domains,
            "visibility": FeedVisibility.PLATFORM,
            "extra": extra,
        }
        # 这是 feed_items 的第二条落库路（#730）：标题、摘要都是外部作者写的，而
        # `_plain_text` 先剥标签再 unescape —— 摘要里的 `&lt;/framework-notice&gt;`
        # 恰好在这一步变成活标签。和 `ingest_items` 过同一道闸，规则只在 ingest 那一处。
        filtered_abstract = bool(metadata.get("abstract") and not values["summary"])
        values, witness = neutralise_author_written(values, via="feed.literature_projection")
        values["extra"] = extra_with_witness(values["extra"], witness)
        if item is None:
            new_values = {
                "id": str(uuid.uuid5(uuid.NAMESPACE_URL, "literature:" + str(catalog_key).lower())),
                "canonical_key": canonical_key,
                **values,
            }
            try:
                if updated_at:
                    new_values["created_at"] = datetime.fromtimestamp(float(updated_at), tz=UTC)
            except (TypeError, ValueError, OSError):
                pass
            if db.get_bind().dialect.name == "postgresql":
                # Several independent collectors can project the same catalog
                # key at once.  A SELECT before INSERT cannot arbitrate that race.
                inserted = await db.execute(pg_insert(FeedItem).values(**new_values).on_conflict_do_nothing())
                if inserted.rowcount:
                    stored += 1
                else:
                    concurrent = (await db.execute(select(FeedItem).where(
                        FeedItem.canonical_key == canonical_key
                    ))).scalar_one_or_none()
                    if concurrent is None:
                        raise RuntimeError("Literature feed identity conflict without canonical match")
                    if concurrent.kind == FeedItemKind.PAPER:
                        _refresh(concurrent, values, filtered_abstract=filtered_abstract)
                    duplicates += 1
                    existing[canonical_key] = concurrent
            else:
                item = FeedItem(**new_values)
                db.add(item)
                existing[canonical_key] = item
                stored += 1
        else:
            _refresh(item, values, filtered_abstract=filtered_abstract)
            duplicates += 1

    await db.flush()
    return ProjectionReport(seen=len(rows), stored=stored, duplicates=duplicates, rejected=rejected)
