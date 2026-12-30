"""Translate the whole current recommendation pool independently of browser pagination."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time

from sqlalchemy import select

from app.config import settings
from app.database import get_session_factory
from app.models.user import User
from app.services.feed import bridge, curation, pool_cache
from app.services.model_backends import credential_is_optional, resolved_api_key, select_effective_backend

logger = logging.getLogger(__name__)


def needs_translation(text: str | None) -> bool:
    return bool(text and re.search(r"[A-Za-z]", text) and not re.search(r"[\u4e00-\u9fff]", text))


def translation_ready(item) -> bool:
    return (not needs_translation(item.title) or bool((item.title_zh or "").strip())) and (
        not needs_translation(item.summary) or bool((item.abstract_zh or "").strip())
    )


def source_key(item) -> str:
    return hashlib.sha256(f"{item.id}\0{item.title}\0{item.summary or ''}".encode()).hexdigest()


def _permitted(card, user):
    """A mixed card can still be translated for an independent subscription."""
    sources = set(card.recommendation_sources)
    return ("project" not in sources or bool(sources - {"project"})
            or curation.is_enabled(user))


class FeedTranslationWorker:
    # External catalog edits (e.g. changes to the local translation index)
    # can bypass ORM hooks. Recheck periodically even without a new revision.
    RECONCILE_SECONDS = 600
    RETRY_SECONDS = 300

    def __init__(self):
        # Only retain the revision and deadline for exhausted queues. No stale
        # paper text, permission decision or model credential survives a tick.
        self._idle: dict[str, tuple[str, float]] = {}
        self.retry_after: dict[tuple[str, str], float] = {}
        self.semaphore = asyncio.Semaphore(max(1, min(settings.feed_translation_concurrency, 8)))

    async def run_once(self) -> int:
        # Import lazily: the HTTP view and worker share exactly the same admission
        # rules. No second, broader candidate pool is translated at the user's cost.
        from app.api.v1.feed import feed_today, preparing_translation_pool
        from app.api.v1.literature import translate_literature_page
        from app.schemas.literature import LiteratureTranslateIn

        factory = get_session_factory()
        async with factory() as db:
            user_ids = list((await db.execute(select(User.id).where(User.is_active.is_(True)))).scalars())
        attempted = 0
        now = time.monotonic()
        self.retry_after = {key: until for key, until in self.retry_after.items() if until > now}
        active = {str(uid) for uid in user_ids}
        self._idle = {uid: state for uid, state in self._idle.items() if uid in active}
        for user_id in user_ids:
            owner = str(user_id)
            async with factory() as db:
                user = await db.get(User, user_id)
                if not user or not user.is_active:
                    continue
                # Check BEFORE building either pool. A change during the build
                # cannot be acknowledged until the next pass observes it.
                revision, _ = await pool_cache.input_keys(db, user, "translation-work")
                now = time.monotonic()
                previous = self._idle.get(owner)
                if previous and previous[0] == revision and now < previous[1]:
                    continue
                self._idle.pop(owner, None)
                backend = await select_effective_backend(db, user, role=bridge.REASONING_ROLE)
                # 自建端点（填了 base_url）不鉴权是正常形态，和 bridge 同一个判据（credential_is_optional）。
                if backend is None or not (resolved_api_key(backend) or credential_is_optional(backend)):
                    continue
                pool = await feed_today(limit=1000000, offset=0, ready_only=False, user=user, db=db)
                preparing = await preparing_translation_pool(user, db)
                next_check = now + self.RECONCILE_SECONDS
                seen = set()

                def candidates(view, limit):
                    nonlocal next_check
                    result = []
                    for card in view.feed:
                        if not _permitted(card, user) or translation_ready(card.item):
                            continue
                        key = source_key(card.item)
                        if key in seen:
                            continue
                        seen.add(key)
                        retry = self.retry_after.get((owner, key), 0)
                        if retry > now:
                            next_check = min(next_check, retry)
                            continue
                        result.append(card)
                        if len(result) == limit:
                            break
                    return result

                capacity = 3 * max(1, min(settings.feed_translation_concurrency, 8))
                batch = candidates(pool, capacity)
                if capacity > 3 or not batch:
                    early = candidates(preparing, 3)
                    batch = batch[:capacity - len(early)] + early
                await db.commit()
            if not batch:
                self._idle[owner] = revision, next_check
                continue

            async def translate_batch(cards):
                async with self.semaphore:
                    part = []
                    try:
                        started = time.monotonic()
                        async with factory() as db:
                            current_user = await db.get(User, user_id)
                            if not current_user or not current_user.is_active:
                                return 0
                            part = [card.item for card in cards if _permitted(card, current_user)]
                            if not part:
                                return 0
                            retry_at = started + self.RETRY_SECONDS
                            for item in part:
                                self.retry_after[(owner, source_key(item))] = retry_at
                            payload = LiteratureTranslateIn(papers=[{
                                "key": str(item.id), "title": item.title[:1000],
                                "abstract": (item.summary or "")[:50000] or None,
                                "doi": item.extra.get("doi"), "url": item.url,
                                "authors": item.authors[:10], "venue": (item.venue or "")[:1000] or None,
                            } for item in part], generate_summaries=False, combine_translation=True)
                            result = await translate_literature_page(
                                payload, user=current_user, db=db, background=True,
                            )
                        logger.info("Feed background translation: papers=%s elapsed=%.2fs status=%s diagnostics=%s",
                                    len(part), time.monotonic() - started, result.status, result.diagnostics)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("Feed background translation batch failed")
                    return len(part)

            attempted += sum(await asyncio.gather(*(
                translate_batch(batch[i:i + 3]) for i in range(0, len(batch), 3)
            )))
        return attempted
