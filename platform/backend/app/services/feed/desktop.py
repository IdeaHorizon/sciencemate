"""One set of subscription, asset and translation loops per personal SQLite DB."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from sqlalchemy.engine import make_url

from app import assembly
from app.config import settings

logger = logging.getLogger(__name__)
CHECK_SECONDS = 5


def queue_path() -> Path | None:
    if (
        assembly.background_collection_enabled()
        or not settings.feed_collector_enabled
        or not settings.feed_external_fetch_enabled
    ):
        return None
    url = make_url(settings.database_url)
    if (
        url.get_backend_name() != "sqlite"
        or not url.database
        or url.database == ":memory:"
        or url.query.get("mode") == "memory"
        or url.query.get("uri") == "true"
    ):
        return None
    db = Path(url.database).resolve()
    return db.with_name(f".{db.name}.feed")


class DesktopQueue:
    """The DB holds the work. Files only coalesce wakeups between launchers."""

    def __init__(self, collector, path: Path):
        self.collector = collector
        self.path = path
        self.handle = None
        self.monitor = None
        self.needs_resume = True

    def forward(self, kind: str) -> bool:
        """Signal a committed preference change without starting a second worker."""
        try:
            (self.path / kind).touch(exist_ok=False)
        except FileExistsError:
            pass
        except OSError:
            logger.exception("Unable to signal the desktop feed owner")
            return False
        return True

    async def check(self) -> bool:
        resumed = False
        if self.handle is None:
            from app.services.harness_imports import harness_module

            self.handle = harness_module("shared.lib.filelock").try_hold(self.path / "owner.lock")
            if self.handle is None:
                return False
            logger.info("Acquired desktop feed queue")
        if self.needs_resume:
            # A transient DB error must not release ownership while any
            # workers started before the failure are still active.
            resumed = await self.collector.resume_saved_subscriptions()
            self.needs_resume = False
        for kind, request in (
            ("subscriptions", self.collector.request_subscription_refresh),
            ("projects", self.collector.request_project_refresh),
        ):
            marker = self.path / kind
            if marker.exists():
                # Claim the signal first. A later commit can set it again even
                # while the previous discovery or translation is in flight.
                marker.unlink()
                request()
                resumed = True
        return resumed

    async def _watch(self):
        while True:
            await asyncio.sleep(CHECK_SECONDS)
            try:
                await self.check()
            except Exception:
                logger.exception("Desktop feed queue check failed, will retry")

    async def start(self) -> bool:
        try:
            resumed = await self.check()
        except Exception:
            # Feed maintenance must never prevent a research session from starting.
            logger.exception("Desktop feed unavailable, will retry")
            resumed = False
        self.monitor = asyncio.create_task(self._watch(), name="desktop-feed-queue")
        return resumed

    async def stop_monitor(self):
        if self.monitor is not None:
            self.monitor.cancel()
            await asyncio.gather(self.monitor, return_exceptions=True)
            self.monitor = None

    def release(self):
        if self.handle is not None:
            self.handle.close()
            self.handle = None
